"""Semantic worker process (GitHub issue #18).

One process owns the Kuzu graph, the embedding model, KG to Kuzu sync and episode
sync. The MCP front never opens the graph; it talks to this process over
127.0.0.1 with a Bearer token and gets an immediate "not ready" answer while the
worker is starting.

Readiness: starting -> db_loading -> model_loading -> ready, or failed(reason).
The database is opened on a thread so /health keeps answering during the load.

Run: engram-overlay.exe --role semantic-worker (frozen) or
python -m core.graph.semantic.worker (source / Docker).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
import sys
import threading
import time
from typing import Any, Callable

from core.graph.semantic import discovery
from core.graph.semantic.owner_lock import OWNER_ENV

logger = logging.getLogger("engram.semantic.worker")

STARTING = "starting"
DB_LOADING = "db_loading"
MODEL_LOADING = "model_loading"
READY = "ready"
FAILED = "failed"

RETRY_AFTER_SECS = {STARTING: 5, DB_LOADING: 10, MODEL_LOADING: 20, FAILED: 60}
DEFAULT_REQUEST_STUCK_SECS = 180.0
DEFAULT_SYNC_STUCK_SECS = 600.0
DEFAULT_QUEUE_MAX = 2000


def _cfg(path: str, default: Any) -> Any:
    try:
        from core.config.runtime_config import get_cfg_value

        return get_cfg_value(path, default)
    except Exception:
        return default


class WorkerRuntime:
    """State machine, in-flight bookkeeping and the upsert queue of one worker."""

    def __init__(
        self,
        *,
        instance_id: str,
        token: str,
        anchor_pid: int = 0,
        db_root: str = "",
        graph_factory: Callable[[], Any] | None = None,
        preload_model: Callable[[Any], None] | None = None,
    ) -> None:
        self.instance_id = instance_id
        self.token = token
        self.anchor_pid = int(anchor_pid or 0)
        self.db_root = db_root
        self._graph_factory = graph_factory or self._default_graph_factory
        self._preload_model = preload_model or self._default_preload_model
        self.state = STARTING
        self.reason = ""
        self.db_ready = False
        self.graph: Any = None
        self.started_wall = time.time()
        self.started_mono = time.monotonic()
        self.server: Any = None
        self._lock = threading.Lock()
        self._inflight: dict[int, tuple[str, float, float]] = {}
        self._next_inflight = 0
        self._cancels: dict[str, threading.Event] = {}
        self.queue: asyncio.Queue | None = None
        self._tasks: list[asyncio.Task] = []
        try:
            from core.install.versioning import resolve_version

            self.version = resolve_version().version
        except Exception:
            self.version = ""

    # -- graph / model loading -----------------------------------------------------

    @staticmethod
    def _default_graph_factory() -> Any:
        from core.graph.semantic.semantic_graph import get_semantic_graph

        return get_semantic_graph()

    @staticmethod
    def _default_preload_model(graph: Any) -> None:
        if getattr(graph, "_encoder", None) is None:
            graph._load_encoder_blocking()

    def _set_state(self, state: str, reason: str = "") -> None:
        with self._lock:
            self.state = state
            self.reason = reason
        logger.info("[semantic-worker] state=%s%s", state, f" reason={reason}" if reason else "")

    async def load(self) -> None:
        self._set_state(DB_LOADING)
        try:
            graph = await asyncio.to_thread(self._graph_factory)
        except Exception as exc:
            self._set_state(FAILED, f"graph construction failed: {type(exc).__name__}: {exc}")
            return
        if not getattr(graph, "enabled", False):
            status: dict = {}
            try:
                status = graph.semantic_status()
            except Exception:
                pass
            default_reason = "semantic graph disabled (kuzu unavailable or database could not be opened)"
            self._set_state(FAILED, str(status.get("reason") or default_reason))
            return
        self.graph = graph
        self.db_ready = True
        self._set_state(MODEL_LOADING)
        try:
            await asyncio.to_thread(self._preload_model, graph)
        except Exception as exc:
            self._set_state(FAILED, f"embedding model load failed: {type(exc).__name__}: {exc}")
            return
        if getattr(graph, "_encoder", None) is False:
            self._set_state(FAILED, str(getattr(graph, "_encoder_error", "") or "embedding model unavailable"))
            return
        self._set_state(READY)

    # -- in-flight bookkeeping -----------------------------------------------------

    def _begin(self, name: str, deadline_secs: float) -> int:
        with self._lock:
            self._next_inflight += 1
            key = self._next_inflight
            self._inflight[key] = (name, time.monotonic(), float(deadline_secs))
            return key

    def _end(self, key: int) -> None:
        with self._lock:
            self._inflight.pop(key, None)

    def deadline_for(self, kind: str) -> float:
        if kind == "sync":
            return float(_cfg("semantic_graph.worker.sync_stuck_secs", DEFAULT_SYNC_STUCK_SECS))
        return float(_cfg("semantic_graph.worker.request_stuck_secs", DEFAULT_REQUEST_STUCK_SECS))

    def cancel_event(self, token: str) -> threading.Event:
        with self._lock:
            event = self._cancels.get(token)
            if event is None:
                if len(self._cancels) >= 64:
                    self._cancels.pop(next(iter(self._cancels)))
                event = self._cancels[token] = threading.Event()
            return event

    def request_cancel(self, token: str) -> bool:
        self.cancel_event(token).set()
        return True

    def _forget_cancel(self, token: str) -> None:
        with self._lock:
            self._cancels.pop(token, None)

    async def execute(self, spec: Any, body: dict) -> Any:
        token = str(body.get("cancel_token") or "")
        cancel = self.cancel_event(token) if token else None
        key = self._begin(spec.name, self.deadline_for(spec.kind))
        try:
            return await spec.handler(self.graph, body, cancel)
        finally:
            self._end(key)
            if token:
                self._forget_cancel(token)

    # -- upsert queue --------------------------------------------------------------

    def enqueue(self, spec: Any, body: dict) -> bool:
        if self.queue is None:
            return False
        try:
            self.queue.put_nowait((spec, body))
        except asyncio.QueueFull:
            return False
        return True

    async def _consume_upserts(self) -> None:
        assert self.queue is not None
        while True:
            spec, body = await self.queue.get()
            key = self._begin(spec.name, self.deadline_for(spec.kind))
            try:
                result = await spec.handler(self.graph, body, None)
                if result is False:
                    logger.warning("[semantic-worker] %s returned False; the next sync repairs it", spec.name)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[semantic-worker] %s failed: %s", spec.name, exc)
            finally:
                self._end(key)
                self.queue.task_done()

    def start_background(self) -> None:
        self.queue = asyncio.Queue(maxsize=int(_cfg("semantic_graph.worker.upsert_queue_max", DEFAULT_QUEUE_MAX)))
        self._tasks = [asyncio.create_task(self.load()), asyncio.create_task(self._consume_upserts())]

    async def stop_background(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # -- readiness gating ----------------------------------------------------------

    def gate(self, spec: Any) -> dict | None:
        """None when the op may run; otherwise the not-ready payload."""
        ready = (self.state == READY) if spec.needs_model else self.db_ready
        if ready:
            return None
        return {
            "error": "semantic_not_ready",
            "state": self.state,
            "reason": self.reason,
            "retry_after_secs": RETRY_AFTER_SECS.get(self.state, 10),
        }

    # -- health --------------------------------------------------------------------

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            inflight = [(name, now - started, deadline) for name, started, deadline in self._inflight.values()]
            state, reason = self.state, self.reason
        semantic: Any = None
        if self.graph is not None:
            try:
                semantic = self.graph.semantic_status()
            except Exception:
                semantic = None
        return {
            "status": "ok",
            "protocol": discovery.PROTOCOL_VERSION,
            "pid": os.getpid(),
            "instance_id": self.instance_id,
            "version": self.version,
            "db_root": self.db_root,
            "state": state,
            "reason": reason,
            "db_ready": self.db_ready,
            "model_ready": state == READY,
            "retry_after_secs": 0 if state == READY else RETRY_AFTER_SECS.get(state, 10),
            "anchor_pid": self.anchor_pid,
            "anchor_alive": discovery.pid_alive(self.anchor_pid) if self.anchor_pid else True,
            "started_at": self.started_wall,
            "uptime_secs": round(now - self.started_mono, 1),
            "inflight": [{"op": name, "age_secs": round(age, 1)} for name, age, _ in inflight],
            "stuck": [name for name, age, deadline in inflight if age > deadline],
            "queue_depth": self.queue.qsize() if self.queue is not None else 0,
            "semantic": semantic,
        }

    def request_exit(self) -> None:
        if self.server is not None:
            self.server.should_exit = True


def build_app(rt: WorkerRuntime):
    from contextlib import asynccontextmanager

    import json

    from starlette.applications import Starlette
    from starlette.responses import JSONResponse as _StarletteJSONResponse
    from starlette.routing import Route

    from core.graph.semantic.ops import OPS

    class JSONResponse(_StarletteJSONResponse):
        """Kuzu rows can carry values json cannot encode (datetimes, ...): stringify, never 500."""

        def render(self, content) -> bytes:
            return json.dumps(content, ensure_ascii=False, allow_nan=True, default=str).encode("utf-8")

    def _denied(request) -> JSONResponse | None:
        if discovery.authorized(request.headers.get("authorization"), rt.token):
            return None
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    async def health(request):
        return _denied(request) or JSONResponse(rt.snapshot())

    async def run_op(request):
        denied = _denied(request)
        if denied is not None:
            return denied
        spec = OPS.get(request.path_params["name"])
        if spec is None:
            return JSONResponse({"error": "unknown_op"}, status_code=404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_body"}, status_code=400)
        not_ready = rt.gate(spec)
        if not_ready is not None:
            return JSONResponse(not_ready, status_code=503)
        if spec.kind == "queued":
            if not rt.enqueue(spec, body):
                payload = {"error": "semantic_not_ready", "state": "queue_full", "retry_after_secs": 30}
                return JSONResponse(payload, status_code=503)
            return JSONResponse({"status": "queued"}, status_code=202)
        try:
            result = await rt.execute(spec, body)
        except KeyError as exc:
            return JSONResponse({"error": "invalid_body", "detail": f"missing {exc}"}, status_code=400)
        except Exception as exc:
            logger.exception("[semantic-worker] op %s failed", spec.name)
            return JSONResponse({"error": "op_failed", "type": type(exc).__name__, "detail": str(exc)}, status_code=500)
        return JSONResponse({"result": result})

    async def cancel(request):
        denied = _denied(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
        except Exception:
            body = {}
        token = str((body or {}).get("token") or "")
        if not token:
            return JSONResponse({"error": "token required"}, status_code=400)
        rt.request_cancel(token)
        return JSONResponse({"status": "cancelling"})

    async def anchor(request):
        denied = _denied(request)
        if denied is not None:
            return denied
        try:
            body = await request.json()
            pid = int(body.get("pid"))
        except Exception:
            return JSONResponse({"error": "pid required"}, status_code=400)
        rt.anchor_pid = pid
        logger.info("[semantic-worker] anchor pid is now %d", pid)
        return JSONResponse({"status": "ok", "anchor_pid": pid})

    async def shutdown(request):
        denied = _denied(request)
        if denied is not None:
            return denied
        rt.request_exit()
        return JSONResponse({"status": "stopping"})

    @asynccontextmanager
    async def lifespan(app):
        rt.start_background()
        try:
            yield
        finally:
            await rt.stop_background()

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/ops/cancel", cancel, methods=["POST"]),
            Route("/ops/anchor", anchor, methods=["POST"]),
            Route("/ops/shutdown", shutdown, methods=["POST"]),
            Route("/ops/{name}", run_op, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def _watch_anchor(rt: WorkerRuntime) -> None:
    """Exit when the anchor process is gone, so an orphaned worker never lingers."""
    while True:
        time.sleep(2.0)
        anchor = rt.anchor_pid
        if anchor and not discovery.pid_alive(anchor):
            logger.warning("[semantic-worker] anchor pid %d is gone; exiting", anchor)
            rt.request_exit()
            time.sleep(15.0)
            os._exit(0)


def _bind(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform != "win32":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(128)
        sock.set_inheritable(True)
        return sock
    except Exception:
        sock.close()
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Engram semantic worker")
    parser.add_argument("--port", type=int, default=0, help="0 picks an ephemeral port")
    parser.add_argument("--anchor-pid", type=int, default=0, help="exit when this pid dies")
    args = parser.parse_args(argv)

    os.environ[OWNER_ENV] = "1"
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s", stream=sys.stderr
        )

    import uvicorn

    from core.config.runtime_config import get_db_root_dir

    instance_id, generated = discovery.new_credentials()
    token = os.environ.pop(discovery.TOKEN_ENV, "") or generated
    anchor_pid = args.anchor_pid or int(os.environ.get("ENGRAM_RUNTIME_PARENT_PID", "0") or 0) or os.getppid()
    db_root = str(get_db_root_dir())
    path = discovery.discovery_path(db_root)

    sock = _bind(args.port)
    port = sock.getsockname()[1]
    rt = WorkerRuntime(instance_id=instance_id, token=token, anchor_pid=anchor_pid, db_root=db_root)
    app = build_app(rt)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    rt.server = server

    discovery.publish_discovery(
        path,
        {
            "port": port,
            "pid": os.getpid(),
            "instance_id": instance_id,
            "token": token,
            "version": rt.version,
            "db_root": db_root,
            "started_at": rt.started_wall,
        },
    )
    logger.info("[semantic-worker] listening on 127.0.0.1:%d pid=%d anchor=%d", port, os.getpid(), anchor_pid)
    threading.Thread(target=_watch_anchor, args=(rt,), daemon=True, name="semantic-worker-anchor").start()
    try:
        server.run(sockets=[sock])
    finally:
        discovery.remove_discovery_if_owner(path, instance_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

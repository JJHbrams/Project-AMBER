"""Client the MCP front uses to reach the semantic worker (GitHub issue #18).

The front never opens Kuzu, loads the embedding model or imports torch. Every
semantic read, write and sync goes through here:

  * async methods use httpx.AsyncClient and are safe on the event loop;
  * the *_sync methods use a shared httpx.Client for plain threads.

Readiness is decided from the supervisor cache without any I/O, so a request made
while the worker is starting raises SemanticNotReady immediately instead of
queueing behind a model load.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import httpx

from core.graph.semantic import supervisor as _supervisor_module

STATUS_TIMEOUT = 0.5
SEARCH_TIMEOUT = 10.0
CONTEXT_TIMEOUT = 2.5
ENQUEUE_TIMEOUT = 5.0
SYNC_TIMEOUT = 900.0
CONNECT_TIMEOUT = 1.0

# Ops the worker answers once the database is open, before the model has loaded.
DB_ONLY_OPS = frozenset({"cypher", "count", "sg_stats", "sg_graph", "memories_scan", "reconcile"})


class SemanticNotReady(RuntimeError):
    """The worker cannot serve this request right now."""

    def __init__(self, state: str, retry_after_secs: float = 5.0, reason: str = "") -> None:
        super().__init__(f"semantic not ready: state={state} retry_after={retry_after_secs}s {reason}".strip())
        self.state = state
        self.retry_after_secs = retry_after_secs
        self.reason = reason

    def payload(self) -> dict:
        """The JSON shape tools return while the worker is not ready."""
        out: dict[str, Any] = {
            "error": "semantic_not_ready",
            "state": self.state,
            "retry_after_secs": self.retry_after_secs,
        }
        if self.reason:
            out["reason"] = self.reason
        return out


class SemanticTimeout(SemanticNotReady):
    """The worker is up but did not answer in time."""

    def __init__(self, op: str, timeout: float) -> None:
        super().__init__("busy", 5.0, f"{op} timed out after {timeout}s")


class SemanticOpError(RuntimeError):
    """The worker accepted the request and the operation failed."""


def _json(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _decode(op: str, response: httpx.Response) -> Any:
    if response.status_code == 503:
        data = _json(response)
        raise SemanticNotReady(
            str(data.get("state") or "unavailable"),
            float(data.get("retry_after_secs") or 5.0),
            str(data.get("reason") or ""),
        )
    if response.status_code == 202:
        return {"status": "queued"}
    if response.status_code != 200:
        data = _json(response)
        detail = data.get("detail") or data.get("error") or ""
        raise SemanticOpError(f"{op}: HTTP {response.status_code} {detail}".strip())
    return _json(response).get("result")


def _timeouts(timeout: float | None) -> httpx.Timeout:
    return httpx.Timeout(timeout, connect=CONNECT_TIMEOUT)


class SemanticClient:
    def __init__(self, supervisor_getter=_supervisor_module.get_supervisor) -> None:
        self._get_supervisor = supervisor_getter
        self._http: httpx.Client | None = None
        self._http_lock = threading.Lock()

    # -- readiness (I/O free) ------------------------------------------------------

    def status(self) -> dict:
        supervisor = self._get_supervisor()
        if supervisor is None:
            return {
                "state": "not_started",
                "reason": "semantic supervisor not started",
                "db_ready": False,
                "model_ready": False,
                "retry_after_secs": 0.0,
                "worker_pid": 0,
                "adopted": False,
                "restarts": 0,
            }
        return supervisor.status()

    def _target(self, op: str) -> tuple[str, str]:
        supervisor = self._get_supervisor()
        status = self.status()
        ready = status["db_ready"] if op in DB_ONLY_OPS else status["model_ready"]
        endpoint = supervisor.endpoint() if supervisor is not None else None
        if not ready or endpoint is None:
            raise SemanticNotReady(status["state"], status["retry_after_secs"], status.get("reason", ""))
        return endpoint

    def is_ready(self) -> bool:
        return bool(self.status()["model_ready"])

    def wait_ready_sync(self, timeout: float, poll: float = 0.5) -> bool:
        """Block a plain thread until the worker is ready or the time is up."""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self.is_ready():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll)

    # -- transport -----------------------------------------------------------------

    def _sync_http(self) -> httpx.Client:
        with self._http_lock:
            if self._http is None:
                self._http = httpx.Client(limits=httpx.Limits(max_connections=32))
            return self._http

    async def acall(self, op: str, body: dict | None = None, *, timeout: float | None = SEARCH_TIMEOUT) -> Any:
        base_url, token = self._target(op)
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with httpx.AsyncClient(timeout=_timeouts(timeout)) as http:
                response = await http.post(f"{base_url}/ops/{op}", json=body or {}, headers=headers)
        except httpx.ConnectTimeout as exc:
            raise SemanticNotReady("unreachable", 5.0, type(exc).__name__) from exc
        except httpx.TimeoutException as exc:
            raise SemanticTimeout(op, timeout or 0.0) from exc
        except httpx.TransportError as exc:
            raise SemanticNotReady("unreachable", 5.0, type(exc).__name__) from exc
        return _decode(op, response)

    def call_sync(self, op: str, body: dict | None = None, *, timeout: float | None = SEARCH_TIMEOUT) -> Any:
        base_url, token = self._target(op)
        headers = {"Authorization": f"Bearer {token}"}
        try:
            response = self._sync_http().post(
                f"{base_url}/ops/{op}", json=body or {}, headers=headers, timeout=_timeouts(timeout)
            )
        except httpx.ConnectTimeout as exc:
            raise SemanticNotReady("unreachable", 5.0, type(exc).__name__) from exc
        except httpx.TimeoutException as exc:
            raise SemanticTimeout(op, timeout or 0.0) from exc
        except httpx.TransportError as exc:
            raise SemanticNotReady("unreachable", 5.0, type(exc).__name__) from exc
        return _decode(op, response)

    def cancel_sync(self, token: str) -> bool:
        """Forward a sync cancel to the worker. Best effort; False when it is unreachable."""
        supervisor = self._get_supervisor()
        endpoint = supervisor.endpoint() if supervisor is not None else None
        if endpoint is None:
            return False
        try:
            self._sync_http().post(
                f"{endpoint[0]}/ops/cancel",
                json={"token": token},
                headers={"Authorization": f"Bearer {endpoint[1]}"},
                timeout=_timeouts(2.0),
            )
        except httpx.HTTPError:
            return False
        return True

    # -- typed helpers (async) -----------------------------------------------------

    async def semantic_search(self, query: str, top_k: int = 5, threshold: float = 0.30) -> list:
        return await self.acall("semantic_search", {"query": query, "top_k": top_k, "threshold": threshold})

    async def semantic_neighbors(self, node_id: str, top_k: int = 5) -> list:
        return await self.acall("semantic_neighbors", {"node_id": node_id, "top_k": top_k})

    async def cypher_query(self, cypher: str) -> list:
        return await self.acall("cypher", {"cypher": cypher})

    async def wiki_reminder(self, query: str, top_k: int = 5, threshold: float = 0.35) -> dict:
        return await self.acall("wiki_reminder", {"query": query, "top_k": top_k, "threshold": threshold})

    async def search_memory_hits(self, **kwargs: Any) -> list:
        return await self.acall("search_memory_hits", kwargs)

    async def semantic_context(self, *, timeout: float = CONTEXT_TIMEOUT, **kwargs: Any) -> dict:
        return await self.acall("context", kwargs, timeout=timeout)

    async def upsert_node(self, **kwargs: Any) -> dict:
        return await self.acall("upsert_node", kwargs, timeout=ENQUEUE_TIMEOUT)

    async def sg_stats(self) -> dict:
        return await self.acall("sg_stats")

    async def sg_graph(self) -> dict:
        return await self.acall("sg_graph")

    async def manual_memories_sync(self, threshold: float | None = None, top_k: int = 3) -> dict:
        body = {"threshold": threshold, "top_k": top_k}
        return await self.acall("manual_memories_sync", body, timeout=SYNC_TIMEOUT)

    async def reconcile(self, apply: bool = False) -> dict:
        return await self.acall("reconcile", {"apply": apply}, timeout=SYNC_TIMEOUT)

    # -- typed helpers (threads) ---------------------------------------------------

    def upsert_node_sync(self, **kwargs: Any) -> dict:
        return self.call_sync("upsert_node", kwargs, timeout=ENQUEUE_TIMEOUT)

    def upsert_episode_sync(self, **kwargs: Any) -> dict:
        return self.call_sync("upsert_episode", kwargs, timeout=ENQUEUE_TIMEOUT)

    def episode_novelty_sync(self, text: str) -> dict:
        return self.call_sync("episode_novelty", {"text": text}, timeout=SEARCH_TIMEOUT)

    def sync_kg_sync(self, cancel_token: str = "") -> dict:
        return self.call_sync("sync_kg", {"cancel_token": cancel_token}, timeout=SYNC_TIMEOUT)

    def memories_scan_sync(self) -> dict:
        return self.call_sync("memories_scan", {}, timeout=SYNC_TIMEOUT)

    def episode_sync_sync(self, scan_result: dict | None, cancel_token: str = "") -> dict:
        body = {"scan_result": scan_result, "cancel_token": cancel_token}
        return self.call_sync("episode_sync", body, timeout=SYNC_TIMEOUT)

    def search_memory_hits_sync(self, **kwargs: Any) -> list:
        return self.call_sync("search_memory_hits", kwargs)


_client = SemanticClient()


def get_semantic_client() -> SemanticClient:
    return _client

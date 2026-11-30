"""MCP-side supervisor of the semantic worker (GitHub issue #18).

A daemon thread polls the worker every 2 s and caches its state; everything the
event loop needs (/health, "is it ready", base URL and token) is read from that
cache and never does I/O. The same code path serves the Windows overlay and the
Docker server, because both run mcp_server.main().

Lifecycle
  * adopt   a healthy, authenticated worker of this version and database whose
            anchor is alive is reused instead of spawning another (saves the
            model reload after an MCP restart); its anchor is moved to us.
  * spawn   otherwise a child is started (frozen: engram-overlay.exe --role
            semantic-worker, source/Docker: python -m core.graph.semantic.worker).
  * restart on death, or when a request is stuck / the worker is unreachable for
            too long. Backoff 5/15/60 s; more than 5 restarts in 10 minutes
            parks the supervisor in failed until the window clears.
"""

from __future__ import annotations

import collections
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from core.graph.semantic import discovery

logger = logging.getLogger("engram.semantic.supervisor")

POLL_SECS = 2.0
HEALTH_TIMEOUT_SECS = 0.5
BACKOFF_SECS = (5.0, 15.0, 60.0)
MAX_RESTARTS = 5
RESTART_WINDOW_SECS = 600.0
UNREACHABLE_RESTART_SECS = 180.0
# A worker importing torch can starve its own event loop for several seconds; keep the last
# known state through such a blip instead of flipping to "unreachable" on one slow poll.
UNREACHABLE_GRACE_SECS = 6.0
FAILED_RESTART_AFTER_SECS = 60.0
STABLE_AFTER_SECS = 120.0
SPAWN_DISCOVERY_WAIT_SECS = 60.0

NOT_STARTED = "not_started"
STARTING = "starting"
UNREACHABLE = "unreachable"
RESTARTING = "restarting"
FAILED = "failed"


def default_worker_command(anchor_pid: int) -> tuple[list[str], str | None]:
    """(argv, cwd) that starts the worker in this build flavour."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--role", "semantic-worker", "--anchor-pid", str(anchor_pid)], None
    root = str(Path(__file__).resolve().parents[3])
    return [sys.executable, "-m", "core.graph.semantic.worker", "--anchor-pid", str(anchor_pid)], root


def _http_get_health(base_url: str, token: str, timeout: float) -> dict:
    import httpx

    response = httpx.get(f"{base_url}/health", headers={"Authorization": f"Bearer {token}"}, timeout=timeout)
    response.raise_for_status()
    return response.json()


def _http_post(base_url: str, token: str, path: str, body: dict, timeout: float) -> None:
    import httpx

    httpx.post(f"{base_url}{path}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=timeout)


def process_start_epoch(pid: int) -> float | None:
    """When the process started (epoch seconds), or None when it cannot be told."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
                if not kernel32.GetProcessTimes(
                    handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user)
                ):
                    return None
                ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
                return ticks / 10_000_000 - 11_644_473_600
            finally:
                kernel32.CloseHandle(handle)
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        start_ticks = int(stat[19])
        boot = next(float(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime"))
        return boot + start_ticks / os.sysconf("SC_CLK_TCK")
    except Exception:
        return None


def kill_verified_worker(info: dict) -> bool:
    """Kill the process a discovery file describes, only if it is provably that worker.

    The file can outlive its worker and the pid can be reused (a container restart
    reuses small pids), so the recorded start time must match the process start
    time. Without proof nothing is killed.
    """
    pid = int(info.get("pid") or 0)
    started = float(info.get("started_at") or 0)
    if not pid or pid in (os.getpid(), os.getppid()) or not started:
        return False
    actual = process_start_epoch(pid)
    if actual is None or abs(actual - started) > 30:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    return True


class SemanticSupervisor:
    def __init__(
        self,
        *,
        command_factory: Callable[[int], tuple[list[str], str | None]] = default_worker_command,
        db_root: str | None = None,
        poll_secs: float = POLL_SECS,
        health_timeout: float = HEALTH_TIMEOUT_SECS,
        backoff: tuple[float, ...] = BACKOFF_SECS,
        max_restarts: int = MAX_RESTARTS,
        restart_window_secs: float = RESTART_WINDOW_SECS,
        unreachable_restart_secs: float = UNREACHABLE_RESTART_SECS,
        unreachable_grace_secs: float = UNREACHABLE_GRACE_SECS,
        failed_restart_after_secs: float = FAILED_RESTART_AFTER_SECS,
        anchor_pid: int | None = None,
        version: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        http_get: Callable[[str, str, float], dict] = _http_get_health,
        http_post: Callable[[str, str, str, dict, float], None] = _http_post,
        log_path: Path | None = None,
        adopt: bool = True,
    ) -> None:
        self._command_factory = command_factory
        self._db_root = db_root
        self._poll_secs = poll_secs
        self._health_timeout = health_timeout
        self._backoff = backoff
        self._max_restarts = max_restarts
        self._window = restart_window_secs
        self._unreachable_restart = unreachable_restart_secs
        self._unreachable_grace = unreachable_grace_secs
        self._failed_restart_after = failed_restart_after_secs
        self._anchor_pid = anchor_pid
        self._version = version
        self._clock = clock
        self._http_get = http_get
        self._http_post = http_post
        self._log_path = log_path
        self._adopt_enabled = adopt
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._adopted_pid = 0
        self._adopted_info: dict | None = None
        self._base_url = ""
        self._token = ""
        self._pending_token = ""
        self._spawned_at = 0.0
        self._health: dict | None = None
        self._state = NOT_STARTED
        self._reason = ""
        self._since = clock()
        self._unreachable_since: float | None = None
        self._failed_since: float | None = None
        self._ready_since: float | None = None
        self._next_spawn_at = 0.0
        self._consecutive = 0
        self._restarts: collections.deque[float] = collections.deque()
        self._total_restarts = 0
        self._adopted = False
        self._last_poll = 0.0

    # -- public, I/O free ----------------------------------------------------------

    def status(self) -> dict:
        """Cached worker state for /health and the not-ready answers. Never does I/O."""
        with self._lock:
            health = self._health or {}
            state, reason = self._state, self._reason
            now = self._clock()
            if state == RESTARTING:
                retry_after = max(1.0, self._next_spawn_at - now)
            elif state == FAILED:
                retry_after = max(1.0, self._next_spawn_at - now) if self._next_spawn_at > now else 60.0
            else:
                retry_after = float(health.get("retry_after_secs") or (5.0 if state != "ready" else 0.0))
            return {
                "state": state,
                "reason": reason,
                "db_ready": bool(health.get("db_ready")) and state not in (NOT_STARTED, RESTARTING, UNREACHABLE),
                "model_ready": state == "ready",
                "retry_after_secs": round(retry_after, 1),
                "worker_pid": int(health.get("pid") or 0),
                "adopted": self._adopted,
                "restarts": self._total_restarts,
                "queue_depth": int(health.get("queue_depth") or 0),
                "since_secs": round(now - self._since, 1),
                "version": health.get("version", ""),
            }

    def endpoint(self) -> tuple[str, str] | None:
        with self._lock:
            if self._base_url and self._token:
                return self._base_url, self._token
        return None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._state, self._reason, self._since = STARTING, "", self._clock()
            self._thread = threading.Thread(target=self._run, name="engram-semantic-supervisor", daemon=True)
            self._thread.start()

    def stop(self, *, kill_worker: bool = False) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10)
        if kill_worker:
            self._kill_current()
        with self._lock:
            self._state, self._reason = NOT_STARTED, ""
            self._base_url = self._token = ""

    # -- supervisor thread ---------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("[semantic-supervisor] tick failed")
            self._stop.wait(self._poll_secs)

    def _set_state(self, state: str, reason: str = "") -> None:
        with self._lock:
            if state != self._state:
                self._since = self._clock()
                logger.info("[semantic-supervisor] state=%s%s", state, f" reason={reason}" if reason else "")
            self._state, self._reason = state, reason

    def _tick(self) -> None:
        now = self._clock()
        self._last_poll = now
        if self._proc is None and not self._adopted_pid:
            self._acquire_worker(now)
            if self._proc is None and not self._adopted_pid:
                return
        self._poll(now)

    def _anchor(self) -> int:
        if self._anchor_pid:
            return int(self._anchor_pid)
        return int(os.environ.get("ENGRAM_RUNTIME_PARENT_PID", "0") or 0) or os.getpid()

    def _discovery_file(self) -> Path:
        return discovery.discovery_path(self._db_root)

    # -- adopt / spawn -------------------------------------------------------------

    def _acquire_worker(self, now: float) -> None:
        while self._restarts and now - self._restarts[0] > self._window:
            self._restarts.popleft()
        if now < self._next_spawn_at:
            return
        if len(self._restarts) > self._max_restarts:
            return
        info = discovery.read_discovery(self._discovery_file())
        if self._adopt_enabled and info and self._try_adopt(info):
            return
        self._spawn(now, stale=info)

    def _try_adopt(self, info: dict) -> bool:
        pid = int(info.get("pid") or 0)
        if not pid or not discovery.pid_alive(pid):
            return False
        base_url = f"http://127.0.0.1:{info['port']}"
        try:
            health = self._http_get(base_url, info["token"], 1.0)
        except Exception:
            return False
        refusal = self._adoption_refusal(info, health)
        if refusal:
            logger.info("[semantic-supervisor] not adopting worker pid=%d: %s", pid, refusal)
            return False
        anchor = self._anchor()
        try:
            self._http_post(base_url, info["token"], "/ops/anchor", {"pid": anchor}, 2.0)
        except Exception:
            return False
        with self._lock:
            self._adopted_pid, self._adopted_info, self._adopted = pid, info, True
            self._base_url, self._token = base_url, info["token"]
            self._health = health
        self._set_state(str(health.get("state") or STARTING), str(health.get("reason") or ""))
        logger.info("[semantic-supervisor] adopted worker pid=%d state=%s anchor=%d", pid, health.get("state"), anchor)
        return True

    def _adoption_refusal(self, info: dict, health: dict) -> str:
        if health.get("protocol") != discovery.PROTOCOL_VERSION:
            return "protocol mismatch"
        same_pid = int(health.get("pid") or 0) == int(info.get("pid") or -1)
        if health.get("instance_id") != info.get("instance_id") or not same_pid:
            return "identity mismatch"
        if self._version is not None and health.get("version") != self._version:
            return "version mismatch"
        if self._db_root is not None:
            if os.path.normcase(str(health.get("db_root"))) != os.path.normcase(str(self._db_root)):
                return "different database"
        if health.get("stuck"):
            return "worker has stuck requests"
        if health.get("state") == "failed":
            return "worker is in failed state"
        return ""

    def _spawn(self, now: float, *, stale: dict | None) -> None:
        if stale and discovery.pid_alive(int(stale.get("pid") or 0)):
            # A live worker that was not adoptable still holds the single-writer lock.
            if kill_verified_worker(stale):
                deadline = time.monotonic() + 5.0
                while discovery.pid_alive(int(stale["pid"])) and time.monotonic() < deadline:
                    time.sleep(0.1)
        anchor = self._anchor()
        argv, cwd = self._command_factory(anchor)
        token = discovery.new_credentials()[1]
        env = os.environ.copy()
        env[discovery.TOKEN_ENV] = token
        env.pop("ENGRAM_RUNTIME_ROLE", None)
        log_handle = self._open_log()
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_handle or subprocess.DEVNULL,
                stderr=subprocess.STDOUT if log_handle else subprocess.DEVNULL,
                creationflags=flags,
            )
        except Exception as exc:
            logger.error("[semantic-supervisor] spawn failed: %s", exc)
            self._restart(f"spawn failed: {type(exc).__name__}: {exc}")
            return
        finally:
            if log_handle is not None:
                log_handle.close()
        with self._lock:
            self._proc, self._adopted, self._adopted_pid, self._adopted_info = proc, False, 0, None
            self._pending_token, self._spawned_at = token, now
            self._base_url = self._token = ""
            self._health = None
        self._set_state(STARTING, "")
        logger.info("[semantic-supervisor] spawned worker pid=%d anchor=%d", proc.pid, anchor)

    def _open_log(self):
        try:
            path = self._log_path or (Path.home() / ".engram" / "semantic-worker.log")
            path.parent.mkdir(parents=True, exist_ok=True)
            from core.observability import log_retention

            log_retention.rotate_if_large(path, 10 * log_retention.MB, 2)
            return open(path, "ab")
        except Exception:
            return None

    # -- polling / restart ---------------------------------------------------------

    def _worker_exited(self) -> str:
        if self._proc is not None:
            code = self._proc.poll()
            if code is not None:
                return f"worker exited with code {code}"
        elif self._adopted_pid and not discovery.pid_alive(self._adopted_pid):
            return "adopted worker is gone"
        return ""

    def _poll(self, now: float) -> None:
        gone = self._worker_exited()
        if gone:
            self._restart(gone)
            return
        if not self._base_url and not self._find_endpoint(now):
            return
        try:
            health = self._http_get(self._base_url, self._token, self._health_timeout)
        except Exception as exc:
            if self._unreachable_since is None:
                self._unreachable_since = now
            waited = now - self._unreachable_since
            if waited > self._unreachable_restart:
                self._restart(f"worker unreachable for {int(waited)}s ({type(exc).__name__})")
            elif waited >= self._unreachable_grace:
                self._set_state(UNREACHABLE, f"{type(exc).__name__}")
            return
        self._unreachable_since = None
        with self._lock:
            self._health = health
        stuck = health.get("stuck") or []
        if stuck:
            self._restart("request stuck: " + ",".join(str(name) for name in stuck))
            return
        state = str(health.get("state") or STARTING)
        reason = str(health.get("reason") or "")
        if state == "ready":
            if self._ready_since is None:
                self._ready_since = now
            if now - self._ready_since > STABLE_AFTER_SECS:
                self._consecutive = 0
        else:
            self._ready_since = None
        if state == "failed":
            if self._failed_since is None:
                self._failed_since = now
            elif now - self._failed_since > self._failed_restart_after:
                self._restart("worker failed: " + reason)
                return
        else:
            self._failed_since = None
        self._set_state(state, reason)

    def _find_endpoint(self, now: float) -> bool:
        """Read the port a freshly spawned worker published."""
        info = discovery.read_discovery(self._discovery_file())
        if info and info.get("token") == self._pending_token:
            with self._lock:
                self._base_url = f"http://127.0.0.1:{info['port']}"
                self._token = self._pending_token
            return True
        if now - self._spawned_at > SPAWN_DISCOVERY_WAIT_SECS:
            self._restart("worker did not publish its endpoint")
        return False

    def _kill_current(self) -> None:
        proc, adopted = self._proc, self._adopted_info
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                logger.warning("[semantic-supervisor] could not kill worker pid=%s", getattr(proc, "pid", "?"))
        elif adopted is not None:
            kill_verified_worker(adopted)
        with self._lock:
            self._proc, self._adopted_pid, self._adopted_info, self._adopted = None, 0, None, False
            self._base_url = self._token = self._pending_token = ""
            self._health = None
        self._unreachable_since = self._failed_since = self._ready_since = None

    def _restart(self, reason: str) -> None:
        logger.warning("[semantic-supervisor] restarting worker: %s", reason)
        self._kill_current()
        now = self._clock()
        self._restarts.append(now)
        self._total_restarts += 1
        while self._restarts and now - self._restarts[0] > self._window:
            self._restarts.popleft()
        if len(self._restarts) > self._max_restarts:
            self._next_spawn_at = self._restarts[0] + self._window
            self._set_state(
                FAILED,
                f"worker restarted {len(self._restarts)} times within {int(self._window)}s; last cause: {reason}",
            )
            return
        delay = self._backoff[min(self._consecutive, len(self._backoff) - 1)]
        self._consecutive += 1
        self._next_spawn_at = now + delay
        self._set_state(RESTARTING, reason)


# -- process-wide instance ---------------------------------------------------------

_supervisor: SemanticSupervisor | None = None
_supervisor_lock = threading.Lock()


def get_supervisor() -> SemanticSupervisor | None:
    """The started supervisor, or None. Never creates or starts one."""
    return _supervisor


def start_supervisor(**kwargs: Any) -> SemanticSupervisor:
    """Create (once) and start the process-wide supervisor. Called by mcp_server.main()."""
    global _supervisor
    with _supervisor_lock:
        if _supervisor is None:
            if "version" not in kwargs:
                try:
                    from core.install.versioning import resolve_version

                    kwargs["version"] = resolve_version().version
                except Exception:
                    pass
            if "db_root" not in kwargs:
                from core.config.runtime_config import get_db_root_dir

                kwargs["db_root"] = str(get_db_root_dir())
            _supervisor = SemanticSupervisor(**kwargs)
        _supervisor.start()
        return _supervisor


def set_supervisor_for_tests(supervisor: SemanticSupervisor | None) -> None:
    global _supervisor
    with _supervisor_lock:
        _supervisor = supervisor

"""Issue #18 step 4: supervisor (spawn, adopt, restart, backoff) and client."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

from core.graph.semantic import discovery, supervisor as supervisor_module
from core.graph.semantic.client import SemanticClient, SemanticNotReady
from core.graph.semantic.supervisor import SemanticSupervisor

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
FAKE = str(HERE / "semantic_fake_worker.py")


@pytest.fixture
def db_root(tmp_path, monkeypatch):
    root = tmp_path / "db"
    root.mkdir()
    monkeypatch.setenv("ENGRAM_SMOKE_DB_DIR", str(root))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]))
    monkeypatch.delenv("ENGRAM_RUNTIME_ROLE", raising=False)
    return root


def fake_command(anchor_pid):
    return [sys.executable, FAKE, "--anchor-pid", str(anchor_pid)], str(ROOT)


def make_supervisor(db_root, tmp_path, **kwargs):
    defaults = dict(
        command_factory=fake_command,
        db_root=str(db_root),
        poll_secs=0.2,
        backoff=(0.2, 0.2, 0.2),
        log_path=tmp_path / "worker.log",
        version=None,
    )
    defaults.update(kwargs)
    return SemanticSupervisor(**defaults)


def _terminate(pid):
    if pid and discovery.pid_alive(pid):
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def wait_for(predicate, timeout=60.0, message="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError(f"timed out waiting for {message}")


def test_spawn_serves_requests_and_cache_is_io_free(db_root, tmp_path):
    sup = make_supervisor(db_root, tmp_path)
    client = SemanticClient(lambda: sup)
    assert client.status()["state"] == "not_started"
    sup.start()
    try:
        wait_for(lambda: sup.status()["model_ready"], message="worker ready")
        hits = asyncio.run(client.semantic_search("hello"))
        assert hits[0]["title"] == "hello"
        started = time.monotonic()
        for _ in range(1000):
            sup.status()
        assert time.monotonic() - started < 1.0
    finally:
        sup.stop(kill_worker=True)


def test_not_ready_is_immediate_while_the_worker_loads(db_root, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_LOAD_DELAY", "6")
    sup = make_supervisor(db_root, tmp_path)
    client = SemanticClient(lambda: sup)
    sup.start()
    try:
        wait_for(lambda: sup.status()["state"] == "db_loading", message="db_loading")
        started = time.monotonic()
        with pytest.raises(SemanticNotReady) as caught:
            asyncio.run(client.semantic_search("hello"))
        assert time.monotonic() - started < 0.5
        assert caught.value.state == "db_loading"
        assert caught.value.payload()["error"] == "semantic_not_ready"
        wait_for(lambda: sup.status()["model_ready"], message="worker ready")
    finally:
        sup.stop(kill_worker=True)


def test_killed_worker_is_restarted(db_root, tmp_path):
    sup = make_supervisor(db_root, tmp_path)
    sup.start()
    try:
        wait_for(lambda: sup.status()["model_ready"], message="first ready")
        first = sup.status()["worker_pid"]
        os.kill(first, 15)
        wait_for(lambda: sup.status()["restarts"] >= 1, message="restart recorded")
        wait_for(lambda: sup.status()["model_ready"] and sup.status()["worker_pid"] != first, message="second ready")
    finally:
        sup.stop(kill_worker=True)


def test_restarted_mcp_adopts_the_live_worker(db_root, tmp_path):
    import httpx

    first = make_supervisor(db_root, tmp_path, anchor_pid=os.getppid())
    first.start()
    worker_pid = 0
    try:
        wait_for(lambda: first.status()["model_ready"], message="first ready")
        worker_pid = first.status()["worker_pid"]
        first.stop()  # the MCP "dies"; the worker is left running
        spawned = []

        def counting_command(anchor):
            spawned.append(anchor)
            return fake_command(anchor)

        second = make_supervisor(db_root, tmp_path, command_factory=counting_command)
        second.start()
        try:
            wait_for(lambda: second.status()["model_ready"], message="adopted ready")
            status = second.status()
            assert status["adopted"] is True and status["worker_pid"] == worker_pid
            assert spawned == [], "adoption must not spawn a second worker"
            base_url, token = second.endpoint()
            health = httpx.get(f"{base_url}/health", headers={"Authorization": f"Bearer {token}"}, timeout=5).json()
            assert health["anchor_pid"] == os.getpid(), "adopting must move the anchor to the new owner"
        finally:
            second.stop()
    finally:
        _terminate(worker_pid)


def test_version_mismatch_replaces_the_worker(db_root, tmp_path):
    first = make_supervisor(db_root, tmp_path)
    first.start()
    old_pid = 0
    try:
        wait_for(lambda: first.status()["model_ready"], message="first ready")
        old_pid = first.status()["worker_pid"]
        first.stop()
        second = make_supervisor(db_root, tmp_path, version="9.9.9")
        second.start()
        try:
            wait_for(
                lambda: second.status()["model_ready"] and second.status()["worker_pid"] != old_pid,
                message="replacement",
            )
            assert second.status()["adopted"] is False
            wait_for(lambda: not discovery.pid_alive(old_pid), timeout=15, message="old worker gone")
        finally:
            second.stop(kill_worker=True)
    finally:
        _terminate(old_pid)


def test_stuck_request_restarts_the_worker(db_root, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_STUCK_AFTER", "1.5")
    sup = make_supervisor(db_root, tmp_path)
    sup.start()
    try:
        wait_for(lambda: sup.status()["model_ready"], message="ready")
        wait_for(lambda: sup.status()["restarts"] >= 1, message="stuck worker restarted")
    finally:
        sup.stop(kill_worker=True)


def test_crash_loop_parks_in_failed_with_the_reason(db_root, tmp_path):
    def crashing(anchor):
        return [sys.executable, "-c", "import sys; sys.exit(3)"], str(ROOT)

    sup = make_supervisor(db_root, tmp_path, command_factory=crashing, backoff=(0.05,), max_restarts=2)
    sup.start()
    try:
        wait_for(lambda: sup.status()["state"] == "failed", timeout=30, message="failed state")
        status = sup.status()
        assert "restarted" in status["reason"] and "code 3" in status["reason"]
        assert status["model_ready"] is False
        client = SemanticClient(lambda: sup)
        with pytest.raises(SemanticNotReady) as caught:
            asyncio.run(client.semantic_search("q"))
        assert caught.value.state == "failed"
    finally:
        sup.stop(kill_worker=True)


def test_backoff_delays_the_next_spawn(db_root, tmp_path):
    spawned = []

    def crashing(anchor):
        spawned.append(time.monotonic())
        return [sys.executable, "-c", "import sys; sys.exit(1)"], str(ROOT)

    sup = make_supervisor(db_root, tmp_path, command_factory=crashing, backoff=(1.0, 2.0), max_restarts=5, poll_secs=0.05)
    sup.start()
    try:
        wait_for(lambda: len(spawned) >= 3, timeout=30, message="three spawns")
        assert spawned[1] - spawned[0] >= 0.9
        assert spawned[2] - spawned[1] >= 1.9
    finally:
        sup.stop(kill_worker=True)


def test_client_without_a_supervisor_says_not_started():
    client = SemanticClient(lambda: None)
    assert client.status()["state"] == "not_started"
    with pytest.raises(SemanticNotReady) as caught:
        asyncio.run(client.cypher_query("RETURN 1"))
    assert caught.value.state == "not_started"


def test_stale_pid_is_never_killed_without_proof():
    me = os.getpid()
    assert supervisor_module.kill_verified_worker({"pid": me, "started_at": time.time()}) is False
    assert supervisor_module.kill_verified_worker({"pid": 0, "started_at": 1}) is False
    # a recorded start time far from the real one means the pid was reused
    assert supervisor_module.kill_verified_worker({"pid": os.getppid() + 100000, "started_at": 1.0}) is False


class _FakeProc:
    pid = 4242

    def __init__(self):
        self.killed = False

    def poll(self):
        return None

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return 0


def test_a_slow_poll_keeps_the_last_state_until_the_grace_expires(tmp_path):
    health = {"state": "model_loading", "db_ready": True, "pid": 4242, "retry_after_secs": 20}
    answers = {"fail": False}

    def http_get(base_url, token, timeout):
        if answers["fail"]:
            raise TimeoutError("starved event loop")
        return dict(health)

    sup = SemanticSupervisor(
        db_root=str(tmp_path), http_get=http_get, unreachable_grace_secs=6.0, unreachable_restart_secs=180.0,
        log_path=tmp_path / "w.log",
    )
    proc = _FakeProc()
    sup._proc, sup._base_url, sup._token = proc, "http://127.0.0.1:1", "t"
    sup._poll(0.0)
    assert sup.status()["state"] == "model_loading"
    answers["fail"] = True
    sup._poll(1.0)
    sup._poll(4.0)
    assert sup.status()["state"] == "model_loading", "a short blip must not flip the state"
    sup._poll(8.0)
    assert sup.status()["state"] == "unreachable"
    assert not proc.killed
    sup._poll(200.0)  # unreachable past the restart limit
    assert proc.killed and sup.status()["state"] == "restarting"
    assert sup.status()["restarts"] == 1

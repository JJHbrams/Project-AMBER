"""Issue #18 step 3: the semantic worker process (state machine, auth, ops)."""

from __future__ import annotations

import os
import threading
import time

from starlette.testclient import TestClient

from core.graph.semantic.worker import READY, WorkerRuntime, build_app

TOKEN = "t" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeGraph:
    enabled = True

    def __init__(self):
        self.upserts = []
        self.cancel_seen = threading.Event()

    def semantic_status(self):
        return {"enabled": True, "state": "ready", "reason": ""}

    async def semantic_search(self, query, top_k=5, threshold=0.3, query_vec=None):
        return [{"id": "n1", "title": query, "type": "concept", "summary": "s", "score": 0.9}]

    async def cypher_query(self, cypher, params=None):
        return [{"cypher": cypher}]

    async def upsert_node(self, **kwargs):
        self.upserts.append(kwargs)
        return True

    async def sync_from_kg(self, cancel_event=None):
        import asyncio

        for _ in range(200):
            if cancel_event is not None and cancel_event.is_set():
                self.cancel_seen.set()
                return {"status": "cancelled"}
            await asyncio.sleep(0.02)
        return {"status": "ok", "nodes": 1}


def make_runtime(graph=None, **kwargs):
    graph = graph if graph is not None else FakeGraph()
    rt = WorkerRuntime(
        instance_id="inst",
        token=TOKEN,
        anchor_pid=os.getpid(),
        graph_factory=kwargs.pop("graph_factory", lambda: graph),
        preload_model=kwargs.pop("preload_model", lambda g: setattr(g, "_encoder", object())),
        **kwargs,
    )
    return rt, graph


def wait_state(client, state, timeout=10):
    deadline = time.monotonic() + timeout
    body = {}
    while time.monotonic() < deadline:
        body = client.get("/health", headers=AUTH).json()
        if body["state"] == state:
            return body
        time.sleep(0.05)
    raise AssertionError(f"worker never reached {state}: {body}")


def test_worker_reaches_ready_and_serves_ops():
    rt, graph = make_runtime()
    with TestClient(build_app(rt)) as client:
        health = wait_state(client, READY)
        assert health["model_ready"] and health["db_ready"] and health["pid"] == os.getpid()
        result = client.post("/ops/semantic_search", json={"query": "q"}, headers=AUTH)
        assert result.status_code == 200
        assert result.json()["result"][0]["title"] == "q"
        queued = client.post("/ops/upsert_node", json={"node_id": "a", "title": "A"}, headers=AUTH)
        assert queued.status_code == 202
        deadline = time.monotonic() + 5
        while not graph.upserts and time.monotonic() < deadline:
            time.sleep(0.02)
        assert graph.upserts and graph.upserts[0]["node_id"] == "a"


def test_requests_without_the_token_are_rejected():
    rt, _ = make_runtime()
    with TestClient(build_app(rt)) as client:
        assert client.get("/health").status_code == 401
        assert client.get("/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.post("/ops/semantic_search", json={"query": "q"}).status_code == 401
        assert client.post("/ops/cancel", json={"token": "x"}).status_code == 401
        assert client.post("/ops/shutdown").status_code == 401
        assert client.post("/ops/nope", json={}, headers=AUTH).status_code == 404


def test_health_answers_while_the_database_loads_and_ops_say_not_ready():
    release = threading.Event()

    def slow_factory():
        release.wait(20)
        return FakeGraph()

    rt, _ = make_runtime(graph_factory=slow_factory)
    with TestClient(build_app(rt)) as client:
        started = time.monotonic()
        health = wait_state(client, "db_loading")
        assert time.monotonic() - started < 5
        assert health["db_ready"] is False
        blocked = client.post("/ops/semantic_search", json={"query": "q"}, headers=AUTH)
        assert blocked.status_code == 503
        body = blocked.json()
        assert body["error"] == "semantic_not_ready" and body["state"] == "db_loading" and body["retry_after_secs"] > 0
        assert client.post("/ops/cypher", json={"cypher": "RETURN 1"}, headers=AUTH).status_code == 503
        release.set()
        wait_state(client, READY)


def test_database_only_ops_work_while_the_model_loads():
    release = threading.Event()

    def slow_model(graph):
        release.wait(20)
        graph._encoder = object()

    rt, _ = make_runtime(preload_model=slow_model)
    with TestClient(build_app(rt)) as client:
        health = wait_state(client, "model_loading")
        assert health["db_ready"] is True
        assert client.post("/ops/cypher", json={"cypher": "RETURN 1"}, headers=AUTH).status_code == 200
        blocked = client.post("/ops/semantic_search", json={"query": "q"}, headers=AUTH)
        assert blocked.status_code == 503 and blocked.json()["state"] == "model_loading"
        release.set()
        wait_state(client, READY)


def test_failed_open_reports_the_reason():
    class Disabled:
        enabled = False

        def semantic_status(self):
            return {"state": "failed", "reason": "semantic graph is owned by another process"}

    rt, _ = make_runtime(graph=Disabled())
    with TestClient(build_app(rt)) as client:
        health = wait_state(client, "failed")
        assert "owned by another process" in health["reason"]
        assert client.post("/ops/semantic_search", json={"query": "q"}, headers=AUTH).status_code == 503


def test_sync_op_is_cancelled_by_token():
    rt, graph = make_runtime()
    with TestClient(build_app(rt)) as client:
        wait_state(client, READY)
        outcome = {}

        def run():
            outcome["resp"] = client.post("/ops/sync_kg", json={"cancel_token": "run-1"}, headers=AUTH)

        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.3)
        assert client.get("/health", headers=AUTH).json()["inflight"][0]["op"] == "sync_kg"
        assert client.post("/ops/cancel", json={"token": "run-1"}, headers=AUTH).status_code == 200
        thread.join(10)
        assert outcome["resp"].json()["result"] == {"status": "cancelled"}
        assert graph.cancel_seen.is_set()


def test_stuck_request_is_reported_in_health():
    rt, _ = make_runtime()
    key = rt._begin("semantic_search", 0.05)
    time.sleep(0.1)
    assert rt.snapshot()["stuck"] == ["semantic_search"]
    rt._end(key)
    assert rt.snapshot()["stuck"] == []


def test_anchor_can_be_moved():
    rt, _ = make_runtime()
    with TestClient(build_app(rt)) as client:
        assert client.post("/ops/anchor", json={"pid": 4242}, headers=AUTH).status_code == 200
        assert client.get("/health", headers=AUTH).json()["anchor_pid"] == 4242

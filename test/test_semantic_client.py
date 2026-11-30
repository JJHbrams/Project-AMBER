"""Issue #18: client error mapping and the op table shared with the worker."""

from __future__ import annotations

import asyncio
import datetime

import httpx
import pytest
from starlette.testclient import TestClient

from core.graph.semantic import client as client_module
from core.graph.semantic.client import (
    DB_ONLY_OPS,
    SemanticClient,
    SemanticNotReady,
    SemanticOpError,
    SemanticTimeout,
)
from core.graph.semantic.ops import OPS


class _Supervisor:
    def __init__(self, ready=True, url="http://127.0.0.1:9"):
        self.ready = ready
        self.url = url

    def status(self):
        return {
            "state": "ready" if self.ready else "starting", "reason": "", "db_ready": self.ready,
            "model_ready": self.ready, "retry_after_secs": 0.0 if self.ready else 5.0,
        }

    def endpoint(self):
        return self.url, "tok"


def _response(status, body):
    return httpx.Response(status, json=body)


def test_db_only_ops_match_the_worker_op_table():
    assert DB_ONLY_OPS == {name for name, spec in OPS.items() if not spec.needs_model}


def test_http_status_mapping():
    decode = client_module._decode
    assert decode("x", _response(200, {"result": [1]})) == [1]
    assert decode("x", _response(202, {"status": "queued"})) == {"status": "queued"}
    with pytest.raises(SemanticNotReady) as caught:
        decode("x", _response(503, {"error": "semantic_not_ready", "state": "model_loading", "retry_after_secs": 20}))
    assert caught.value.state == "model_loading" and caught.value.retry_after_secs == 20.0
    with pytest.raises(SemanticOpError):
        decode("x", _response(500, {"error": "op_failed", "detail": "boom"}))


def test_not_ready_payload_has_the_tool_shape():
    payload = SemanticNotReady("db_loading", 10.0, "opening").payload()
    assert payload == {"error": "semantic_not_ready", "state": "db_loading", "retry_after_secs": 10.0, "reason": "opening"}


def test_unreachable_worker_and_timeouts_degrade_to_not_ready(monkeypatch):
    client = SemanticClient(lambda: _Supervisor(url="http://127.0.0.1:9"))  # nothing listens on port 9
    with pytest.raises(SemanticNotReady) as caught:
        asyncio.run(client.semantic_search("q"))
    assert caught.value.state == "unreachable"
    with pytest.raises(SemanticNotReady):
        client.call_sync("semantic_search", {"query": "q"})

    async def _timeout(*args, **kwargs):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx.AsyncClient, "post", _timeout)
    with pytest.raises(SemanticTimeout) as timed_out:
        asyncio.run(client.semantic_search("q"))
    assert isinstance(timed_out.value, SemanticNotReady) and timed_out.value.state == "busy"


def test_db_only_ops_pass_the_gate_before_the_model_is_ready():
    class _DbOnly(_Supervisor):
        def status(self):
            return {"state": "model_loading", "reason": "", "db_ready": True, "model_ready": False, "retry_after_secs": 20.0}

    client = SemanticClient(lambda: _DbOnly())
    assert client._target("cypher")[1] == "tok"
    with pytest.raises(SemanticNotReady):
        client._target("semantic_search")


def test_cancel_sync_is_best_effort():
    assert SemanticClient(lambda: None).cancel_sync("run") is False
    assert SemanticClient(lambda: _Supervisor(url="http://127.0.0.1:9")).cancel_sync("run") is False


def test_worker_serialises_values_json_cannot_encode():
    from core.graph.semantic.worker import WorkerRuntime, build_app

    class Graph:
        enabled = True

        def semantic_status(self):
            return {}

        async def cypher_query(self, cypher, params=None):
            return [{"created": datetime.datetime(2026, 11, 30, 12, 0, 0), "score": 0.5}]

    token = "k" * 32
    rt = WorkerRuntime(
        instance_id="i", token=token, graph_factory=Graph, preload_model=lambda g: setattr(g, "_encoder", object())
    )
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(build_app(rt)) as http:
        import time

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not http.get("/health", headers=headers).json()["model_ready"]:
            time.sleep(0.05)
        reply = http.post("/ops/cypher", json={"cypher": "RETURN 1"}, headers=headers)
    assert reply.status_code == 200
    assert reply.json()["result"][0]["created"].startswith("2026-11-30")

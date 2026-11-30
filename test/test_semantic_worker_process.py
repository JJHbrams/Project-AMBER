"""Issue #18 step 3: the worker against a real Kuzu database and as a real process."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from starlette.testclient import TestClient

from core.graph.semantic import discovery
from core.graph.semantic.worker import READY, WorkerRuntime, build_app

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "t" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _wait_ready(client, timeout=60):
    deadline = time.monotonic() + timeout
    body = {}
    while time.monotonic() < deadline:
        body = client.get("/health", headers=AUTH).json()
        if body["state"] == READY:
            return body
        time.sleep(0.1)
    raise AssertionError(f"worker never became ready: {body}")


def test_worker_owns_a_real_kuzu_database(tmp_path):
    import numpy as np

    from core.graph.semantic.semantic_graph import SemanticGraph

    class Encoder:
        def encode(self, text, normalize_embeddings=True, show_progress_bar=False):
            vec = np.zeros(384, dtype="float32")
            vec[abs(hash(text)) % 384] = 1.0
            return vec

    db_path = tmp_path / "semantic_graph"
    holder = {}

    def factory():
        holder["graph"] = SemanticGraph(db_path=str(db_path))
        return holder["graph"]

    rt = WorkerRuntime(
        instance_id="inst", token=TOKEN, anchor_pid=os.getpid(), graph_factory=factory,
        preload_model=lambda g: setattr(g, "_encoder", Encoder()),
    )
    try:
        with TestClient(build_app(rt)) as client:
            _wait_ready(client)
            body = {"node_id": "n1", "title": "Graph", "node_type": "concept", "tags": [], "summary": "kuzu owner"}
            assert client.post("/ops/upsert_node", json=body, headers=AUTH).status_code == 202
            deadline = time.monotonic() + 30
            count = 0
            while time.monotonic() < deadline and count < 1:
                reply = client.post("/ops/count", json={"cypher": "MATCH (n:KGNode) RETURN count(n)"}, headers=AUTH)
                count = reply.json()["result"]
                time.sleep(0.1)
            assert count == 1
            stats = client.post("/ops/sg_stats", json={}, headers=AUTH).json()["result"]
            assert stats["enabled"] and stats["kg_nodes"] == 1
            found = client.post("/ops/semantic_search", json={"query": "kuzu owner", "threshold": -1}, headers=AUTH)
            assert found.status_code == 200
    finally:
        if "graph" in holder:
            holder["graph"].close()


def test_worker_process_publishes_discovery_and_shuts_down(tmp_path):
    import httpx

    db_root = tmp_path / "db"
    db_root.mkdir()
    token = "s" * 32
    env = {
        **os.environ,
        "ENGRAM_SMOKE_DB_DIR": str(db_root),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        discovery.TOKEN_ENV: token,
        "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]),
    }
    env.pop("ENGRAM_RUNTIME_ROLE", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "core.graph.semantic.worker", "--anchor-pid", str(os.getpid())],
        cwd=str(ROOT), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    path = discovery.discovery_path(db_root)
    headers = {"Authorization": f"Bearer {token}"}
    try:
        deadline = time.monotonic() + 90
        info = None
        while time.monotonic() < deadline and info is None:
            info = discovery.read_discovery(path)
            time.sleep(0.2)
        assert info is not None, "worker never published its discovery file"
        assert info["token"] == token and info["pid"] == proc.pid
        base = f"http://127.0.0.1:{info['port']}"
        assert httpx.get(f"{base}/health", timeout=5).status_code == 401
        health = httpx.get(f"{base}/health", headers=headers, timeout=5).json()
        assert health["pid"] == proc.pid and health["anchor_pid"] == os.getpid()
        assert httpx.post(f"{base}/ops/shutdown", headers=headers, timeout=5).status_code == 200
        assert proc.wait(timeout=90) == 0
        assert not path.exists(), "the worker must remove its discovery file on exit"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)

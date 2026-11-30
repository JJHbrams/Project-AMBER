"""Issue #18 step 5: what the MCP front answers while the semantic worker is not ready."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import mcp_server as server
from core.graph.semantic.client import SemanticClient, SemanticNotReady, SemanticOpError


class _NotReady:
    """A client whose worker is still loading the model."""

    def status(self):
        return {
            "state": "model_loading", "reason": "", "db_ready": True, "model_ready": False,
            "retry_after_secs": 20.0, "worker_pid": 1, "adopted": False, "restarts": 0,
        }

    def is_ready(self):
        return False

    def _raise(self, *args, **kwargs):
        raise SemanticNotReady("model_loading", 20.0)

    semantic_search = semantic_neighbors = cypher_query = wiki_reminder = upsert_node = _raise
    sg_stats = sg_graph = manual_memories_sync = reconcile = _raise

    def sync_kg_sync(self, cancel_token=""):
        raise SemanticNotReady("model_loading", 20.0)


class _Ready(_NotReady):
    def __init__(self):
        self.upserts = []

    async def upsert_node(self, **kwargs):
        self.upserts.append(kwargs)
        return {"status": "queued"}

    async def semantic_search(self, query, top_k=5, threshold=0.3):
        return [{"id": "n1", "title": query}]


class _Kg:
    def __init__(self, tmp):
        self.tmp = tmp
        self.node = {"id": "note-a", "title": "Note A", "type": "concept", "tags": [], "summary": "s"}

    def create_note_file(self, title, content, note_type, tags, links, vault, subdir=""):
        return Path(self.tmp) / "note-a.md"

    def get_node(self, identifier):
        return dict(self.node)

    def update_node_progress(self, node_id, **kwargs):
        return True

    def patch_section(self, node_id, **kwargs):
        return {"status": "ok"}


def _assert_not_ready(testcase, payload):
    testcase.assertEqual(payload["error"], "semantic_not_ready")
    testcase.assertEqual(payload["state"], "model_loading")
    testcase.assertEqual(payload["retry_after_secs"], 20.0)


class SearchToolsNotReadyTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_tools_return_the_not_ready_shape_immediately(self):
        with patch.object(server, "get_semantic_client", return_value=_NotReady()):
            for result in (
                await server.kg_semantic_search("q"),
                await server.kg_semantic_neighbors("n"),
                await server.kg_cypher("MATCH (n:KGNode) RETURN n LIMIT 1"),
            ):
                self.assertIsInstance(result, list)
                _assert_not_ready(self, result[0])
            wiki = await server.kg_wiki_reminder("q")
            _assert_not_ready(self, wiki)
            self.assertEqual((wiki["wiki_hits"], wiki["episode_hits"]), ([], []))

    async def test_dangerous_cypher_is_still_refused_before_any_worker_call(self):
        with patch.object(server, "get_semantic_client", side_effect=AssertionError("must not be reached")):
            result = await server.kg_cypher("DROP TABLE KGNode")
        self.assertIn("차단", result[0]["error"])

    async def test_ready_worker_answers_search(self):
        with patch.object(server, "get_semantic_client", return_value=_Ready()):
            self.assertEqual((await server.kg_semantic_search("q"))[0]["title"], "q")

    async def test_manage_tools_defer_without_touching_sync_status(self):
        before = dict(server._load_sync_status())
        with patch.object(server, "get_semantic_client", return_value=_NotReady()):
            reconcile = await server.memories_reconcile()
            synced = await server.memories_sync()
        for payload in (reconcile, synced):
            self.assertEqual(payload["status"], "deferred")
            _assert_not_ready(self, payload)
        self.assertEqual(server._load_sync_status()["state"], before["state"])


class WriteToolsNotReadyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.kg = _Kg(self._tmp.name)
        self._patches = [
            patch.object(server, "get_kg", return_value=self.kg),
            patch.object(server, "_vault", return_value=Path(self._tmp.name)),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    async def test_note_writes_succeed_and_report_semantic_pending(self):
        with patch.object(server, "get_semantic_client", return_value=_NotReady()):
            created = await server.kg_add_note("Note A", "body")
            updated = await server.kg_update_node("note-a", "new summary")
            patched = await server.kg_patch_section("note-a", "## Goal", "text")
        self.assertEqual(created["status"], "created")
        self.assertEqual(updated["status"], "ok")
        self.assertEqual(patched["status"], "ok")
        for result in (created, updated, patched):
            self.assertEqual(result["semantic"], "pending")

    async def test_ready_worker_queues_the_upsert_without_a_semantic_flag(self):
        client = _Ready()
        with patch.object(server, "get_semantic_client", return_value=client):
            created = await server.kg_add_note("Note A", "body")
            updated = await server.kg_update_node("note-a", "new summary")
        self.assertNotIn("semantic", created)
        self.assertNotIn("semantic", updated)
        self.assertEqual([u["force_reembed"] for u in client.upserts], [False, True])
        self.assertEqual(client.upserts[0]["node_id"], "note-a")

    async def test_worker_op_failure_also_degrades_to_pending(self):
        class _Broken(_NotReady):
            async def upsert_node(self, **kwargs):
                raise SemanticOpError("upsert_node: HTTP 500")

        with patch.object(server, "get_semantic_client", return_value=_Broken()):
            created = await server.kg_add_note("Note A", "body")
        self.assertEqual(created["semantic"], "pending")


class HttpAndHealthNotReadyTests(unittest.IsolatedAsyncioTestCase):
    async def test_sg_routes_return_503_with_the_state(self):
        with patch.object(server, "get_semantic_client", return_value=_NotReady()):
            for handler in (server._http_sg_stats, server._http_sg_graph):
                response = await handler(None)
                self.assertEqual(response.status_code, 503)
                _assert_not_ready(self, json.loads(response.body))

            class _Request:
                async def json(self):
                    return {"q": "x", "node_id": "n"}

            for handler in (server._http_sg_search, server._http_sg_neighbors):
                response = await handler(_Request())
                self.assertEqual(response.status_code, 503)
                _assert_not_ready(self, json.loads(response.body))

    async def test_health_reads_only_the_supervisor_cache(self):
        class _Spy(_NotReady):
            calls = 0

            def status(self):
                _Spy.calls += 1
                return super().status()

        with patch.object(server, "get_semantic_client", return_value=_Spy()):
            response = await server._http_health(None)
        semantic = json.loads(response.body)["semantic"]
        self.assertEqual(_Spy.calls, 1)
        self.assertEqual(semantic["state"], "model_loading")
        self.assertIsNone(semantic["enabled"])
        self.assertTrue(semantic["db_ready"])
        self.assertFalse(semantic["model_ready"])
        self.assertIn("bundle_check", semantic)

    async def test_health_without_a_supervisor_says_not_started(self):
        with patch.object(server, "get_semantic_client", return_value=SemanticClient(lambda: None)):
            response = await server._http_health(None)
        self.assertEqual(json.loads(response.body)["semantic"]["state"], "not_started")


class MemorySearchFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_search_falls_back_to_keywords_when_not_ready(self):
        from core.memory import store

        class _Rows:
            def fetchall(self):
                return [{"content": "keyword fallback memory about retrieval", "keywords": "retrieval"}]

        class _Connection:
            def execute(self, *args, **kwargs):
                return _Rows()

            def close(self):
                pass

        with (
            patch.object(store, "_semantic_client", return_value=_NotReady()),
            patch.object(store, "get_connection", return_value=_Connection()),
        ):
            hits = await store.search_memory_hits("retrieval")
            found = await store.search_memories("retrieval")
        self.assertEqual(hits, [])
        self.assertEqual(found, ["keyword fallback memory about retrieval"])

    async def test_episode_embedding_is_skipped_quietly_when_not_ready(self):
        from core.memory import store

        with patch.object(store, "_semantic_client", return_value=_NotReady()):
            store._async_upsert_episode("1", "content", "kw", "1")  # must not raise


class ImportHygieneTests(unittest.TestCase):
    def test_front_never_loads_kuzu_or_the_embedding_stack(self):
        import os
        import subprocess

        code = (
            "import sys, mcp_server\n"
            "heavy = [m for m in ('kuzu', 'torch', 'sentence_transformers', 'transformers') if m in sys.modules]\n"
            "print('HEAVY=' + ','.join(heavy))\n"
        )
        root = str(Path(__file__).resolve().parent.parent)
        env = {
            **os.environ,
            "ENGRAM_RUNTIME_MODE": "headless-service",
            "PYTHONPATH": os.pathsep.join([root, os.environ.get("PYTHONPATH", "")]),
        }
        done = subprocess.run(
            [sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True, timeout=120
        )
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        self.assertIn("HEAVY=", done.stdout)
        self.assertEqual(done.stdout.split("HEAVY=")[-1].strip(), "")


if __name__ == "__main__":
    unittest.main()

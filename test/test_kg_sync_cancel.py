"""세션 후 sync 의 KG 단계가 증분 sync_vault 로 돌고, 워치독 취소에도 진척이 남는지.

2026-09-15(마지막 성공) ~ 2026-11-27: 세션 후 sync 가 매번 볼트 전체를 다시 처리하다 워치독(240s)에
잘려 뒤 단계가 한 번도 돌지 못했다(AUD-A3).
"""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.graph.knowledge import knowledge_graph
from core.graph.knowledge.knowledge_graph import KnowledgeGraph


class SyncVaultCancelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.docs = Path(self._tmp.name) / "docs"
        self.docs.mkdir()
        self._db = str(Path(self._tmp.name) / "kg.db")

        def gc():
            c = sqlite3.connect(self._db)
            c.row_factory = sqlite3.Row
            return c

        self._patch = patch("core.graph.knowledge.knowledge_graph.get_connection", side_effect=gc)
        self._patch.start()
        # 취소 지점을 정하려면 순회 순서가 고정돼야 한다(rglob 순서는 보장되지 않음).
        orig = knowledge_graph.iter_wiki_md_files
        self._order = patch.object(knowledge_graph, "iter_wiki_md_files", side_effect=lambda p: sorted(orig(p)))
        self._order.start()
        self.kg = KnowledgeGraph()

    def tearDown(self):
        self._order.stop()
        self._patch.stop()
        self._tmp.cleanup()

    def _write(self, rel, fm):
        p = self.docs / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"---\n{fm}\n---\n\n본문\n", encoding="utf-8")
        return p

    def _rows(self, sql):
        c = sqlite3.connect(self._db)
        try:
            return c.execute(sql).fetchall()
        finally:
            c.close()

    def _cancel_after(self, n):
        calls = {"n": 0}

        def should_cancel():
            calls["n"] += 1
            return calls["n"] > n

        return should_cancel

    def test_cancel_returns_flag_and_keeps_progress(self):
        for name in ("a", "b", "c", "d"):
            self._write(f"{name}.md", f"id: {name}\ntitle: {name.upper()}")

        first = self.kg.sync_vault(self.docs, should_cancel=self._cancel_after(2))
        self.assertTrue(first.get("cancelled"))
        self.assertEqual(first["synced"], 2)

        second = self.kg.sync_vault(self.docs)
        self.assertFalse(second.get("cancelled", False))
        # 앞서 반영한 2개는 mtime 으로 건너뛰고 나머지만 처리한다.
        self.assertEqual((second["synced"], second["unchanged"]), (2, 2))
        self.assertEqual(len(self._rows("SELECT id FROM kg_nodes")), 4)

    def test_cancelled_run_still_resolves_links_of_synced_files(self):
        self._write("a.md", "id: a\ntitle: A")
        self._write("b.md", "id: b\ntitle: B\nlinks:\n  - a")
        self._write("c.md", "id: c\ntitle: C")
        res = self.kg.sync_vault(self.docs, should_cancel=self._cancel_after(2))
        self.assertTrue(res.get("cancelled"))
        # a·b 는 반영됐고 다음 실행은 mtime 으로 둘을 건너뛴다 — 링크를 지금 못 풀면 영영 빠진다.
        edges = {(r[0], r[1]) for r in self._rows("SELECT from_id, to_id FROM kg_edges")}
        self.assertIn(("b", "a"), edges)

    def test_cancelled_run_does_not_prune(self):
        self._write("a.md", "id: a\ntitle: A")
        gone = self._write("b.md", "id: b\ntitle: B")
        self.kg.sync_vault(self.docs)
        gone.unlink()

        res = self.kg.sync_vault(self.docs, should_cancel=lambda: True)
        self.assertTrue(res.get("cancelled"))
        self.assertEqual(res["pruned"], [])
        self.assertEqual({r[0] for r in self._rows("SELECT id FROM kg_nodes")}, {"a", "b"})

        done = self.kg.sync_vault(self.docs)
        self.assertEqual({r[0] for r in self._rows("SELECT id FROM kg_nodes")}, {"a"})
        self.assertTrue(done["pruned"])


class PostSessionSyncUsesIncrementalPathTest(unittest.TestCase):
    def test_sqlite_kg_stage_calls_sync_vault_not_full_loop(self):
        src = (Path(__file__).resolve().parents[1] / "mcp_server.py").read_text(encoding="utf-8")
        start = src.index("def _sqlite_kg_sync():")
        body = src[start: src.index("_run_stage(\"sqlite_kg_sync\"", start)]
        self.assertIn("sync_vault(", body)
        self.assertIn("should_cancel=_sync_cancel.is_set", body)
        self.assertNotIn(".sync_file(", body)
        self.assertNotIn("resolve_links(docs_dir)", body)


if __name__ == "__main__":
    unittest.main()

"""Issue #18 step 7: post-session sync delegates its semantic stages to the worker."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import mcp_server as server
from core.graph.semantic.client import SemanticNotReady

SCAN = {
    "checkpoint_id": 9,
    "saved_checkpoint_id": 7,
    "sqlite_max_memory_id": 9,
    "kuzu_episode_count": 9,
    "drift": {"missing_ids": [], "stale_ids": [], "unlinked_episode_ids": []},
}


class _InlineThread:
    def __init__(self, target, **kwargs):
        self.target = target

    def start(self):
        self.target()


class FakeWorkerClient:
    def __init__(self, ready=True, kg_result=None, die_in=None):
        self.ready = ready
        self.kg_result = kg_result or {"status": "ok", "nodes": 3}
        self.die_in = die_in
        self.calls = []
        self.cancelled = []

    def is_ready(self):
        return self.ready

    def status(self):
        return {"state": "model_loading", "retry_after_secs": 20.0, "reason": ""}

    def _maybe_die(self, name):
        if self.die_in == name:
            raise SemanticNotReady("unreachable", 5.0)

    def sync_kg_sync(self, cancel_token=""):
        self.calls.append(("sync_kg", cancel_token))
        self._maybe_die("sync_kg")
        return dict(self.kg_result)

    def memories_scan_sync(self):
        self.calls.append(("memories_scan", None))
        return dict(SCAN)

    def episode_sync_sync(self, scan_result, cancel_token=""):
        self.calls.append(("episode_sync", cancel_token))
        return {**SCAN, "status": "success", "processed": 2, "post_sync_scan": dict(SCAN)}

    def cancel_sync(self, token):
        self.cancelled.append(token)
        return True


class _Kg:
    def sync_vault(self, docs_dir, lock_timeout=60, should_cancel=None):
        return {"synced": 0, "skipped": 0, "unchanged": 0, "pruned": []}


class PostSessionWorkerStageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = self.temp.name
        Path(self.root, "docs").mkdir()
        self.cfg = {"sync.semantic_ready_wait_secs": 0, "sync.cooldown_secs": 0, "sync.kg_lock_timeout_secs": 1}
        real = server.get_cfg_value
        self._patches = [
            patch.object(server, "get_db_root_dir", return_value=self.root),
            patch.object(server, "get_cfg_value", side_effect=lambda key, default=None: self.cfg.get(key, real(key, default))),
            patch("core.graph.knowledge.get_kg", return_value=_Kg()),
        ]
        for p in self._patches:
            p.start()
        server._SYNC_STATUS = None
        server._post_session_sync_running.clear()
        server._sync_gate.set()
        server._sync_cancel.clear()
        server._last_sync_completed_at = 0.0
        server._active_sync_run_id = None

    def tearDown(self):
        server._post_session_sync_running.clear()
        server._sync_gate.clear()
        server._sync_cancel.clear()
        server._SYNC_STATUS = None
        server._active_sync_run_id = None
        for p in reversed(self._patches):
            p.stop()
        self.temp.cleanup()

    def _run_sync(self, client):
        with (
            patch.object(server, "get_semantic_client", return_value=client),
            patch.object(server.threading, "Thread", _InlineThread),
        ):
            return server._schedule_post_session_sync()

    def test_success_runs_every_semantic_stage_on_the_worker_under_the_run_id(self):
        client = FakeWorkerClient()
        result = self._run_sync(client)
        status = server._load_sync_status()
        self.assertTrue(result["scheduled"])
        self.assertEqual(status["state"], "success")
        self.assertIsNotNone(status["last_success_at"])
        self.assertEqual(status["checkpoint_id"], 9)
        for stage in ("kuzu_kg_sync", "sqlite_memory_scan", "episode_sync"):
            self.assertEqual(status["stages"][stage]["status"], "success", stage)
        run_id = result["run_id"]
        self.assertEqual(
            client.calls, [("sync_kg", run_id), ("memories_scan", None), ("episode_sync", run_id)]
        )
        self.assertGreater(server._last_sync_completed_at, 0.0)

    def test_worker_not_ready_defers_the_run_without_recording_a_success(self):
        client = FakeWorkerClient(ready=False)
        self._run_sync(client)
        status = server._load_sync_status()
        self.assertEqual(status["state"], "deferred")
        self.assertIsNone(status["last_success_at"])
        self.assertIsNone(status["last_error"])
        self.assertEqual(status["stages"]["sqlite_kg_sync"]["status"], "success")
        self.assertEqual(status["stages"]["kuzu_kg_sync"]["status"], "deferred")
        self.assertEqual(status["stages"]["kuzu_kg_sync"]["detail"]["error"], "semantic_not_ready")
        self.assertNotIn("episode_sync", status["stages"])
        self.assertEqual(client.calls, [])
        self.assertEqual(server._last_sync_completed_at, 0.0, "a deferred run must not start the cooldown")

    def test_deferred_run_is_retried_by_the_idle_check_without_waiting_for_the_interval(self):
        self._run_sync(FakeWorkerClient(ready=False))
        from datetime import datetime, timezone

        status = dict(server._load_sync_status(), last_success_at=datetime.now(timezone.utc).isoformat())
        self.assertTrue(server._idle_sync_due(status, datetime.now(timezone.utc), {"idle_interval_secs": 21600}))
        status["state"] = "success"
        self.assertFalse(server._idle_sync_due(status, datetime.now(timezone.utc), {"idle_interval_secs": 21600}))

    def test_run_waits_for_a_worker_that_becomes_ready_in_time(self):
        self.cfg["sync.semantic_ready_wait_secs"] = 10
        client = FakeWorkerClient(ready=False)
        threading.Timer(0.7, lambda: setattr(client, "ready", True)).start()
        started = time.monotonic()
        self._run_sync(client)
        self.assertEqual(server._load_sync_status()["state"], "success")
        self.assertLess(time.monotonic() - started, 8)

    def test_worker_dying_mid_stage_defers_instead_of_failing(self):
        client = FakeWorkerClient(die_in="sync_kg")
        self._run_sync(client)
        status = server._load_sync_status()
        self.assertEqual(status["state"], "deferred")
        self.assertEqual(status["stages"]["kuzu_kg_sync"]["status"], "deferred")
        self.assertIsNone(status["last_error"])

    def test_cancelled_worker_stage_ends_the_run_as_cancelled(self):
        client = FakeWorkerClient(kg_result={"status": "cancelled"})
        self._run_sync(client)
        status = server._load_sync_status()
        self.assertEqual(status["state"], "cancelled")
        self.assertEqual(status["stages"]["kuzu_kg_sync"]["status"], "cancelled")
        self.assertIsNone(status["last_success_at"])

    def test_watchdog_cancel_is_forwarded_to_the_worker_under_the_active_run_id(self):
        client = FakeWorkerClient()
        server._active_sync_run_id = "run-42"
        with patch.object(server, "get_semantic_client", return_value=client):
            server._cancel_sync_run()
        self.assertTrue(server._sync_cancel.is_set())
        self.assertEqual(client.cancelled, ["run-42"])

    def test_cancel_without_an_active_run_only_sets_the_local_event(self):
        client = FakeWorkerClient()
        with patch.object(server, "get_semantic_client", return_value=client):
            server._cancel_sync_run()
        self.assertTrue(server._sync_cancel.is_set())
        self.assertEqual(client.cancelled, [])

    def test_waiting_for_the_worker_stops_when_the_run_is_cancelled(self):
        self.cfg["sync.semantic_ready_wait_secs"] = 30
        server._sync_cancel.set()
        client = FakeWorkerClient(ready=False)
        started = time.monotonic()
        with patch.object(server, "get_semantic_client", return_value=client):
            with self.assertRaises(server._SyncCancelled):
                server._call_semantic_stage(lambda c, t: {}, "run-1")
        self.assertLess(time.monotonic() - started, 2)


if __name__ == "__main__":
    unittest.main()

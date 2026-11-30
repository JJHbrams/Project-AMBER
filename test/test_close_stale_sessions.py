import json
from datetime import datetime, timedelta
from unittest.mock import patch

from core.memory import transcript_recovery as rec
from core.storage.db import get_connection
from scripts.dev import close_stale_sessions as cs

NOW = datetime(2026, 11, 30, 12, 0, 0)
FMT = "%Y-%m-%d %H:%M:%S"


def _ts(delta):
    return (NOW - delta).strftime(FMT)


def _session(scope, last, *, with_msg=True):
    conn = get_connection()
    try:
        with conn:
            sid = conn.execute("INSERT INTO sessions (scope_key, started_at) VALUES (?,?)",
                               (scope, _ts(timedelta(days=60)))).lastrowid
            if with_msg:
                conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                             (sid, "user", "body", _ts(last)))
        return int(sid)
    finally:
        conn.close()


def _row(sid):
    conn = get_connection()
    try:
        return conn.execute("SELECT ended_at, close_reason FROM sessions WHERE id=?", (sid,)).fetchone()
    finally:
        conn.close()


def _seed():
    stale = _session("overlay", timedelta(days=10))
    recent = _session("overlay", timedelta(hours=23))
    boundary = _session("project:x", timedelta(hours=24, minutes=1))
    owned = _session("overlay", timedelta(days=10))
    conn = get_connection()
    try:
        with conn:
            conn.execute(
                "INSERT INTO root_cli_owners (client_token, pid, started_at, status, session_id) VALUES (?,?,?,?,?)",
                ("t", 1, 1.0, "running", owned))
    finally:
        conn.close()
    return stale, recent, boundary, owned


def test_plan_counts_per_scope_and_keeps_recent_and_running(engram_db_dir):
    _seed()
    plan = cs.build_plan(engram_db_dir, now=NOW)
    assert plan["totals"] == {"open": 4, "close": 2, "keep_recent": 1, "keep_running_root": 1}
    assert plan["by_scope"]["overlay"]["close"] == 1
    assert plan["by_scope"]["project:x"]["close"] == 1


def test_apply_closes_at_last_activity_and_second_run_is_zero(engram_db_dir):
    stale, recent, boundary, owned = _seed()
    plan = cs.build_plan(engram_db_dir, now=NOW)
    res = cs.apply_plan(engram_db_dir, plan)
    assert res == {"planned": 2, "closed": 2}
    row = _row(stale)
    assert row["close_reason"] == "maintenance_stale"
    assert row["ended_at"] == _ts(timedelta(days=10))
    assert _row(recent)["ended_at"] is None
    assert _row(owned)["ended_at"] is None
    assert cs.build_plan(engram_db_dir, now=NOW)["totals"]["close"] == 0
    assert cs.verify(engram_db_dir, planned=2, now=NOW)["ok"]


def test_empty_session_uses_started_at(engram_db_dir):
    sid = _session("overlay", timedelta(0), with_msg=False)
    plan = cs.build_plan(engram_db_dir, now=NOW)
    assert plan["totals"]["close"] == 1
    cs.apply_plan(engram_db_dir, plan)
    assert _row(sid)["ended_at"] == _ts(timedelta(days=60))


def test_cli_report_has_counts_only_and_apply_refuses_when_overlay_runs(engram_db_dir, tmp_path):
    stale, _recent, _boundary, _owned = _seed()
    out = tmp_path / "r.json"
    assert cs.main(["--db-dir", str(engram_db_dir), "--json-out", str(out)]) == 0
    raw = out.read_text(encoding="utf-8")
    assert "body" not in raw
    assert "overlay" in json.loads(raw)["plan"]["by_scope"]
    bad = {"ok": False, "problems": ["engram-overlay process is running"]}
    with patch.object(rec, "preflight", return_value=bad):
        code = cs.main(["--db-dir", str(engram_db_dir), "--apply", "--backup-dir", str(tmp_path / "bk")])
    assert code == 3
    assert _row(stale)["ended_at"] is None

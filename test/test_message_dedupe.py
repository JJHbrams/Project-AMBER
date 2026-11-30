import json
import sqlite3
from unittest.mock import patch

import pytest

from core.memory import message_dedupe as dd
from core.memory import transcript_recovery as rec
from core.storage.archive import get_archive_connection
from core.storage.db import get_connection


def _session(scope="overlay") -> int:
    conn = get_connection()
    try:
        with conn:
            return int(conn.execute("INSERT INTO sessions (scope_key) VALUES (?)", (scope,)).lastrowid)
    finally:
        conn.close()


def _msg(sid, role, content, uuid=None, cwd="") -> int:
    conn = get_connection()
    try:
        with conn:
            return int(conn.execute(
                "INSERT INTO messages (session_id, role, content, source_cwd, source_uuid) VALUES (?,?,?,?,?)",
                (sid, role, content, cwd, uuid)).lastrowid)
    finally:
        conn.close()


def _ids(sid):
    conn = get_connection()
    try:
        return [r[0] for r in conn.execute("SELECT id FROM messages WHERE session_id=? ORDER BY id", (sid,))]
    finally:
        conn.close()


def _set_watermark(sid, last_id, claims=()):
    conn = get_connection()
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO session_checkpoints (session_id, last_message_id) VALUES (?,?)",
                         (sid, last_id))
            for cid, status in claims:
                conn.execute(
                    "INSERT INTO session_checkpoint_claims (session_id,last_message_id,claim_id,status,claimed_at) "
                    "VALUES (?,?,?,?,1.0)", (sid, cid, f"c{cid}", status))
    finally:
        conn.close()


def _watermark(sid):
    conn = get_connection()
    try:
        return conn.execute("SELECT last_message_id FROM session_checkpoints WHERE session_id=?", (sid,)).fetchone()[0]
    finally:
        conn.close()


def _claims(sid):
    conn = get_connection()
    try:
        return sorted((r[0], r[1]) for r in conn.execute(
            "SELECT last_message_id, status FROM session_checkpoint_claims WHERE session_id=?", (sid,)))
    finally:
        conn.close()


def _run(db_dir, *, d2=False):
    eplan = dd.plan_engram(db_dir)
    aplan = dd.plan_archive(db_dir)
    e = dd.apply_engram(db_dir, eplan, apply_d2=d2)
    a = dd.apply_archive(db_dir, aplan, apply_d2=d2)
    dd.apply_persona_remap(db_dir, aplan["persona_remap"])
    return eplan, aplan, e, a


def _turn(sid, role, content, ts="2026-11-01 10:00:00", uuid=None) -> int:
    conn = get_archive_connection(None)
    try:
        with conn:
            return int(conn.execute(
                "INSERT INTO turns (session_id, scope_key, role, content, ts, source_uuid) VALUES (?,?,?,?,?,?)",
                (sid, "overlay", role, content, ts, uuid)).lastrowid)
    finally:
        conn.close()


def test_d1_keeps_smallest_id_and_remaps_watermark_and_claims(engram_db_dir):
    sid = _session()
    a1 = _msg(sid, "user", "same")
    b1 = _msg(sid, "assistant", "reply")
    _msg(sid, "user", "same")
    b2 = _msg(sid, "assistant", "reply")
    c = _msg(sid, "user", "unique")
    _set_watermark(sid, b2, claims=[(b2, "completed"), (c, "completed")])

    eplan, _a, e, _r = _run(engram_db_dir)
    assert eplan["counts"]["d1_rows"] == 2
    assert e["rows_deleted"] == 2
    assert _ids(sid) == [a1, b1, c]
    assert _watermark(sid) == b1
    assert _claims(sid) == [(b1, "completed"), (c, "completed")]


def test_abandoned_processing_claim_does_not_block_but_a_live_one_does(engram_db_dir):
    import time as _time
    old = _session()
    _msg(old, "user", "dup")
    o2 = _msg(old, "user", "dup")
    # claimed_at=1.0 → older than the checkpoint lease: abandoned (real DB had 70-89 day old ones).
    _set_watermark(old, o2, claims=[(o2, "processing")])
    live = _session()
    _msg(live, "user", "dup")
    l2 = _msg(live, "user", "dup")
    conn = get_connection()
    try:
        with conn:
            conn.execute(
                "INSERT INTO session_checkpoint_claims (session_id,last_message_id,claim_id,status,claimed_at) "
                "VALUES (?,?,?,?,?)", (live, l2, "live", "processing", _time.time()))
    finally:
        conn.close()

    e = dd.apply_engram(engram_db_dir, dd.plan_engram(engram_db_dir))
    assert len(_ids(old)) == 1
    assert len(_ids(live)) == 2
    assert e["skipped_reasons"] == {"processing_claim": 1}


def test_different_cwd_is_not_a_duplicate(engram_db_dir):
    sid = _session()
    _msg(sid, "user", "same", cwd="C:/a")
    _msg(sid, "user", "same", cwd="C:/b")
    assert dd.plan_engram(engram_db_dir)["counts"]["d1_rows"] == 0


def test_uuid_on_later_copy_moves_to_kept_row(engram_db_dir):
    sid = _session()
    kept = _msg(sid, "user", "hello")
    other = _msg(sid, "assistant", "x")
    _msg(sid, "user", "hello", uuid="uuid-late")
    plan = dd.plan_engram(engram_db_dir)
    assert plan["counts"]["d1_uuid_moves"] == 1
    dd.apply_engram(engram_db_dir, plan)
    assert _ids(sid) == [kept, other]
    conn = get_connection()
    try:
        assert conn.execute("SELECT source_uuid FROM messages WHERE id=?", (kept,)).fetchone()[0] == "uuid-late"
    finally:
        conn.close()
    assert dd.verify(engram_db_dir)["ok"]


def test_apply_is_idempotent(engram_db_dir):
    sid = _session()
    _msg(sid, "user", "dup")
    _msg(sid, "user", "dup")
    _turn(sid, "user", "dup")
    _turn(sid, "user", "dup")
    _run(engram_db_dir)
    eplan, aplan, e, a = _run(engram_db_dir)
    assert eplan["counts"]["d1_rows"] == 0 and aplan["counts"]["d1_rows"] == 0
    assert e["rows_deleted"] == 0 and a["rows_deleted"] == 0


def test_archive_dedupe_keeps_fts_in_step_and_verifies(engram_db_dir):
    sid = _session()
    keep = _turn(sid, "user", "needle text here")
    _turn(sid, "user", "needle text here")
    _turn(sid, "user", "needle text here", ts="2026-11-02 10:00:00")
    _turn(sid, "user", "with uuid", uuid="u1")
    _turn(sid, "user", "with uuid", uuid="u2")
    before = dd.plan_archive(engram_db_dir)["counts"]
    assert before["d1_rows"] == 1
    assert before["d1_rows_if_ts_ignored"] == 2
    _run(engram_db_dir)
    ver = dd.verify(engram_db_dir)
    assert ver["ok"], ver
    assert ver["checks"]["archive_fts_docs"] == ver["checks"]["archive_turns"] == 4
    conn = get_archive_connection(None)
    try:
        sql = "SELECT COUNT(*) FROM turns WHERE session_id=? AND content=?"
        assert conn.execute(sql, (sid, "needle text here")).fetchone()[0] == 2
        assert conn.execute("SELECT MIN(id) FROM turns WHERE content=?", ("needle text here",)).fetchone()[0] == keep
    finally:
        conn.close()


def test_persona_pointer_follows_kept_turn(engram_db_dir):
    sid = _session()
    keep = _turn(sid, "user", "dup")
    gone = _turn(sid, "user", "dup")
    conn = get_connection()
    try:
        with conn:
            conn.execute(
                "INSERT INTO persona_examples (prompt_text, response_text, source_turn_id) VALUES (?,?,?)",
                ("p", "r", gone))
    except sqlite3.OperationalError:
        pytest.skip("persona_examples schema differs")
    finally:
        conn.close()
    aplan = dd.plan_archive(engram_db_dir)
    assert aplan["persona_remap"] == {gone: keep}
    dd.apply_archive(engram_db_dir, aplan)
    assert dd.apply_persona_remap(engram_db_dir, aplan["persona_remap"]) == 1


def _reingest(first_sid, second_sid):
    for role, text in (("user", "q1"), ("assistant", "a1"), ("user", "q2"), ("assistant", "a2")):
        _msg(first_sid, role, text)
    for role, text in (("user", "q1"), ("assistant", "a1"), ("user", "q2"), ("assistant", "a2"), ("user", "fresh")):
        _msg(second_sid, role, text)


def test_d2_is_reported_but_not_deleted_without_flag(engram_db_dir):
    first, second = _session(), _session()
    _reingest(first, second)
    plan = dd.plan_engram(engram_db_dir)
    assert plan["counts"]["d2_rows"] == 4
    assert plan["counts"]["d1_rows"] == 0
    result = dd.apply_engram(engram_db_dir, plan)
    assert result["rows_deleted"] == 0
    assert len(_ids(second)) == 5
    assert len(_ids(first)) == 4


def test_d2_deleted_only_with_explicit_flag(engram_db_dir):
    first, second = _session(), _session()
    _reingest(first, second)
    plan = dd.plan_engram(engram_db_dir)
    result = dd.apply_engram(engram_db_dir, plan, apply_d2=True)
    assert result["rows_deleted"] == 4
    assert len(_ids(second)) == 1
    assert len(_ids(first)) == 4


def test_d2_needs_three_consecutive(engram_db_dir):
    first, second = _session(), _session()
    _msg(first, "user", "q1")
    _msg(first, "assistant", "a1")
    _msg(second, "user", "q1")
    _msg(second, "assistant", "a1")
    _msg(second, "user", "other")
    assert dd.plan_engram(engram_db_dir)["counts"]["d2_rows"] == 0


def test_cli_dry_run_writes_counts_only_and_apply_verifies(engram_db_dir, tmp_path):
    from scripts.dev import dedupe_messages as cli

    sid = _session()
    _msg(sid, "user", "secret body text")
    _msg(sid, "user", "secret body text")
    out = tmp_path / "report.json"
    assert cli.main(["--db-dir", str(engram_db_dir), "--json-out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "secret body text" not in text
    assert json.loads(text)["engram"]["d1_rows"] == 1
    assert len(_ids(sid)) == 2

    ok_pre = {"ok": True, "problems": [], "free_bytes": 1, "need_bytes": 1}
    with patch.object(rec, "preflight", return_value=ok_pre):
        code = cli.main(["--db-dir", str(engram_db_dir), "--apply", "--backup-dir", str(tmp_path / "bk"),
                         "--json-out", str(out)])
    assert code == 0
    assert len(_ids(sid)) == 1
    assert (tmp_path / "bk" / "engram.db").exists()
    assert json.loads(out.read_text(encoding="utf-8"))["verify"]["ok"] is True


def test_cli_refuses_apply_while_overlay_runs(engram_db_dir, tmp_path):
    from scripts.dev import dedupe_messages as cli

    sid = _session()
    _msg(sid, "user", "x")
    _msg(sid, "user", "x")
    bad_pre = {"ok": False, "problems": ["engram-overlay process is running"]}
    with patch.object(rec, "preflight", return_value=bad_pre):
        code = cli.main(["--db-dir", str(engram_db_dir), "--apply", "--backup-dir", str(tmp_path / "bk")])
    assert code == 3
    assert len(_ids(sid)) == 2

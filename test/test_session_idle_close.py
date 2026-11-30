import os
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from core.graph.semantic import stm_promoter
from core.memory import store
from core.memory.capture_state import CaptureState
from core.storage.db import get_connection

NOW = datetime(2026, 11, 30, 12, 0, 0)
FMT = "%Y-%m-%d %H:%M:%S"


def _ts(delta: timedelta) -> str:
    return (NOW - delta).strftime(FMT)


def _session(started: timedelta, *, native: str = "", scope: str = "overlay", last_msg: timedelta | None = None) -> int:
    conn = get_connection()
    try:
        with conn:
            sid = conn.execute(
                "INSERT INTO sessions (scope_key, started_at, native_session_id) VALUES (?,?,?)",
                (scope, _ts(started), native),
            ).lastrowid
            if last_msg is not None:
                conn.execute(
                    "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                    (sid, "user", "hello", _ts(last_msg)),
                )
        return int(sid)
    finally:
        conn.close()


def _row(sid: int):
    conn = get_connection()
    try:
        return conn.execute("SELECT ended_at, close_reason, continued_from_session_id FROM sessions WHERE id=?", (sid,)).fetchone()
    finally:
        conn.close()


def _idle(**kw):
    kw.setdefault("capture_state", CaptureState(Path(os.devnull).parent / "does-not-exist-capture.json"))
    return stm_promoter.maybe_idle_close(now=NOW, **kw)


def test_close_reason_column_migrated():
    conn = get_connection()
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    finally:
        conn.close()
    assert "close_reason" in cols


def test_boundary_7h59m_stays_open_and_8h_closes():
    young = _session(timedelta(days=2), last_msg=timedelta(hours=7, minutes=59))
    edge = _session(timedelta(days=2), last_msg=timedelta(hours=8))
    result = _idle()
    assert result["closed"] == 1
    assert _row(young)["ended_at"] is None
    row = _row(edge)
    assert row["ended_at"] == _ts(timedelta(hours=8))  # 닫은 시각이 아니라 마지막 활동 시각
    assert row["close_reason"] == "idle"


def test_running_root_owned_session_is_excluded():
    owned = _session(timedelta(days=3), last_msg=timedelta(days=3))
    free = _session(timedelta(days=3), last_msg=timedelta(days=3))
    conn = get_connection()
    try:
        with conn:
            conn.execute(
                "INSERT INTO root_cli_owners (client_token, pid, started_at, status, session_id) VALUES ('t1', 1, 1.0, 'running', ?)",
                (owned,),
            )
    finally:
        conn.close()
    _idle()
    assert _row(owned)["ended_at"] is None
    assert _row(free)["ended_at"] is not None


def test_idle_close_runs_no_summary_note_or_reflection():
    sid = _session(timedelta(days=3), last_msg=timedelta(days=3))
    boom = AssertionError("idle close must not run summary/note/reflection side effects")
    with patch.object(store, "close_session", side_effect=boom), \
         patch.object(store, "append_session_close_daily_note", side_effect=boom), \
         patch.object(stm_promoter, "_summarize_working_memory_with_claude", side_effect=boom), \
         patch.object(stm_promoter, "flag_reflection_event_from_recent_session", side_effect=boom), \
         patch.object(stm_promoter, "maybe_promote", side_effect=boom):
        result = _idle()
    assert result["closed"] == 1
    assert _row(sid)["close_reason"] == "idle"
    conn = get_connection()
    try:
        assert conn.execute("SELECT summary FROM sessions WHERE id=?", (sid,)).fetchone()[0] is None
    finally:
        conn.close()


def test_double_close_is_idempotent():
    sid = _session(timedelta(days=3), last_msg=timedelta(days=3))
    assert _idle()["closed"] == 1
    first = _row(sid)["ended_at"]
    assert _idle()["closed"] == 0
    assert store.close_idle_session(sid, "idle", "2026-01-01 00:00:00") is False
    assert _row(sid)["ended_at"] == first


def test_message_arriving_between_candidate_query_and_update_keeps_session_open():
    sid = _session(timedelta(days=3), last_msg=timedelta(days=3))
    real = store.close_idle_session

    def late_message_then_close(*args, **kwargs):
        conn = get_connection()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                    (sid, "user", "just arrived", _ts(timedelta(minutes=1))),
                )
        finally:
            conn.close()
        return real(*args, **kwargs)

    with patch.object(store, "close_idle_session", side_effect=late_message_then_close):
        result = _idle()
    assert result["closed"] == 0
    assert _row(sid)["ended_at"] is None


def test_close_idle_session_cutoff_guard():
    sid = _session(timedelta(days=3), last_msg=timedelta(hours=1))
    assert store.close_idle_session(sid, "idle", _ts(timedelta(hours=1)), cutoff=_ts(timedelta(hours=8))) is False
    assert _row(sid)["ended_at"] is None
    assert store.close_idle_session(sid, "idle", _ts(timedelta(hours=1)), cutoff=_ts(timedelta(hours=1))) is True


def test_empty_session_closes_after_one_hour():
    fresh = _session(timedelta(minutes=59))
    old = _session(timedelta(minutes=61))
    _idle()
    assert _row(fresh)["ended_at"] is None
    row = _row(old)
    assert row["ended_at"] == _ts(timedelta(minutes=61))
    assert row["close_reason"] == "idle"


def test_active_transcript_keeps_session_open(tmp_path):
    native = "11111111-2222-3333-4444-555555555555"
    quiet = _session(timedelta(days=3), native=native, last_msg=timedelta(days=3))
    transcript = tmp_path / f"{native}.jsonl"
    transcript.write_text("{}", encoding="utf-8")
    state = CaptureState(tmp_path / "state.json")
    state.update(transcript, 0, st=os.stat(transcript))

    # mtime 이 방금이라 닫지 않는다.
    stm_promoter.maybe_idle_close(now=datetime.now(), capture_state=state)
    assert _row(quiet)["ended_at"] is None

    # mtime 을 9시간 전으로 돌리면 닫힌다.
    old = (datetime.now() - timedelta(hours=9)).timestamp()
    os.utime(transcript, (old, old))
    stm_promoter.maybe_idle_close(now=datetime.now(), capture_state=state)
    assert _row(quiet)["ended_at"] is not None


def test_resume_creates_continued_session_and_never_reopens():
    native = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    first = _session(timedelta(days=3), native=native, last_msg=timedelta(days=3))
    _idle()
    closed = _row(first)["ended_at"]
    assert closed is not None

    resumed = store.resolve_session_id_by_native(native, "overlay")
    assert resumed != first
    assert _row(resumed)["continued_from_session_id"] == first
    assert _row(resumed)["ended_at"] is None
    assert _row(first)["ended_at"] == closed  # 되살리지 않는다
    # 열린 세션이 있으면 같은 세션을 돌려준다.
    assert store.resolve_session_id_by_native(native, "overlay") == resumed


def test_resume_chains_to_most_recent_ended_session():
    native = "99999999-bbbb-cccc-dddd-eeeeeeeeeeee"
    older = _session(timedelta(days=5), native=native, last_msg=timedelta(days=5))
    newer = _session(timedelta(days=4), native=native, last_msg=timedelta(days=4))
    _idle()
    resumed = store.resolve_session_id_by_native(native, "overlay")
    assert _row(resumed)["continued_from_session_id"] == newer
    assert _row(older)["ended_at"] is not None


def test_link_continuation_for_bootstrap_created_session():
    native = "77777777-bbbb-cccc-dddd-eeeeeeeeeeee"
    old = _session(timedelta(days=3), native=native, last_msg=timedelta(days=3))
    _idle()
    fresh = store.create_session(scope_key="overlay")
    assert store.link_continuation_by_native(fresh, native) == old
    assert _row(fresh)["continued_from_session_id"] == old
    # 이미 이어졌으면 다시 덮어쓰지 않는다.
    assert store.link_continuation_by_native(fresh, native) is None


def test_max_per_run_limits_closures():
    ids = [_session(timedelta(days=3), last_msg=timedelta(days=3)) for _ in range(5)]
    assert _idle(max_per_run=2)["closed"] == 2
    assert sum(1 for i in ids if _row(i)["ended_at"] is None) == 3

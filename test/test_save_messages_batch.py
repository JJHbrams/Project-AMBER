"""save_messages_batch: 한 트랜잭션, 멱등 재전송, 아카이브 보충, 세션 분리, 일시 오류는 예외."""

import sqlite3
from pathlib import Path

import pytest

from core.memory import store
from core.memory.transcript_recovery import live_message_text
from core.storage.archive import get_archive_path

SCOPE = "overlay"


def _rec(uuid, text, native="n1", role="user", ts="2026-11-27T01:02:03.000Z", cwd=""):
    return {"role": role, "text": text, "uuid": uuid, "timestamp": ts,
            "session_uuid": native, "cwd": cwd}


def _messages(db_dir):
    conn = sqlite3.connect(str(Path(db_dir) / "engram.db"))
    try:
        return conn.execute(
            "SELECT id, session_id, role, content, source_uuid FROM messages ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _archive_rows(db_dir):
    conn = sqlite3.connect(str(get_archive_path(db_dir)))
    try:
        return conn.execute(
            "SELECT session_id, scope_key, role, content, source_uuid FROM turns ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _close(db_dir, sid):
    conn = sqlite3.connect(str(Path(db_dir) / "engram.db"))
    with conn:
        conn.execute("UPDATE sessions SET ended_at=? WHERE id=?", ("2026-11-27 01:00:00", sid))
    conn.close()


def test_single_transaction_and_input_order(engram_db_dir, monkeypatch):
    store.resolve_session_id_by_native("n1", SCOPE)  # 세션을 먼저 만들어 둔다
    trace = []
    real = store.get_connection

    def traced(*a, **k):
        conn = real(*a, **k)
        conn.set_trace_callback(trace.append)
        return conn

    monkeypatch.setattr(store, "get_connection", traced)
    recs = [_rec("u-%d" % i, "msg %d" % i) for i in range(5)]
    res = store.save_messages_batch(recs, SCOPE)
    assert res == {"saved": 5, "duplicate": 0, "skipped_permanent": 0}
    assert trace.count("BEGIN IMMEDIATE") == 1
    assert sum(1 for s in trace if s.startswith("INSERT OR IGNORE INTO messages")) == 5
    assert trace.count("COMMIT") == 1
    begin = trace.index("BEGIN IMMEDIATE")
    commit = trace.index("COMMIT")
    assert all(begin < i < commit for i, s in enumerate(trace) if "INTO messages" in s)
    rows = _messages(engram_db_dir)
    assert [r[4] for r in rows] == ["u-0", "u-1", "u-2", "u-3", "u-4"]


def test_resend_is_all_duplicate_and_archive_is_not_doubled(engram_db_dir):
    recs = [_rec("u-%d" % i, "msg %d" % i) for i in range(3)]
    assert store.save_messages_batch(recs, SCOPE)["saved"] == 3
    res = store.save_messages_batch(recs, SCOPE)
    assert res == {"saved": 0, "duplicate": 3, "skipped_permanent": 0}
    assert len(_messages(engram_db_dir)) == 3
    assert len(_archive_rows(engram_db_dir)) == 3


def test_archive_is_backfilled_when_messages_were_duplicates(engram_db_dir):
    recs = [_rec("u-%d" % i, "msg %d" % i) for i in range(3)]
    store.save_messages_batch(recs, SCOPE)
    conn = sqlite3.connect(str(get_archive_path(engram_db_dir)))
    with conn:
        conn.execute("DELETE FROM turns")
    conn.close()
    assert _archive_rows(engram_db_dir) == []
    res = store.save_messages_batch(recs, SCOPE)
    assert res["duplicate"] == 3 and res["saved"] == 0
    assert [r[4] for r in _archive_rows(engram_db_dir)] == ["u-0", "u-1", "u-2"]


def test_archive_failure_raises_and_retry_heals(engram_db_dir, monkeypatch):
    import core.storage.archive as archive_mod

    real = archive_mod.get_archive_connection
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)

    monkeypatch.setattr(archive_mod, "get_archive_connection", flaky)
    recs = [_rec("u-%d" % i, "msg %d" % i) for i in range(2)]
    with pytest.raises(sqlite3.OperationalError):
        store.save_messages_batch(recs, SCOPE)
    assert len(_messages(engram_db_dir)) == 2     # messages 는 이미 커밋됐다
    assert _archive_rows(engram_db_dir) == []     # 아카이브만 비었다
    res = store.save_messages_batch(recs, SCOPE)  # 재시도
    assert res["duplicate"] == 2
    assert len(_archive_rows(engram_db_dir)) == 2


def test_sessions_are_split_per_native(engram_db_dir):
    recs = [_rec("a1", "x", native="nA"), _rec("b1", "y", native="nB"), _rec("a2", "z", native="nA")]
    res = store.save_messages_batch(recs, SCOPE)
    assert res["saved"] == 3
    rows = {r[4]: r[1] for r in _messages(engram_db_dir)}
    assert rows["a1"] == rows["a2"]
    assert rows["a1"] != rows["b1"]
    arch = {r[4]: r[0] for r in _archive_rows(engram_db_dir)}
    assert arch == rows


def test_closed_session_is_reresolved_once(engram_db_dir, monkeypatch):
    stale = store.create_session(scope_key=SCOPE)
    _close(engram_db_dir, stale)
    real = store.resolve_session_id_by_native
    calls = []

    def fake(native, scope_key=None, project_keys=None):
        calls.append(native)
        if len(calls) == 1:
            return stale  # 경쟁으로 닫힌 세션을 돌려준 상황
        return real(native, scope_key, project_keys)

    monkeypatch.setattr(store, "resolve_session_id_by_native", fake)
    res = store.save_messages_batch([_rec("u-1", "hello"), _rec("u-2", "world")], SCOPE)
    assert res == {"saved": 2, "duplicate": 0, "skipped_permanent": 0}
    assert len(calls) == 2
    sids = {r[1] for r in _messages(engram_db_dir)}
    assert len(sids) == 1 and stale not in sids


def test_closed_session_after_reresolve_is_permanent(engram_db_dir, monkeypatch):
    stale = store.create_session(scope_key=SCOPE)
    _close(engram_db_dir, stale)
    monkeypatch.setattr(store, "resolve_session_id_by_native", lambda *a, **k: stale)
    res = store.save_messages_batch([_rec("u-1", "hello"), _rec("u-2", "world")], SCOPE)
    assert res == {"saved": 0, "duplicate": 0, "skipped_permanent": 2}
    assert _messages(engram_db_dir) == []


def test_no_session_for_scope_is_permanent(engram_db_dir):
    rec = _rec("u-1", "hello", native="")
    res = store.save_messages_batch([rec], "scope-without-sessions")
    assert res == {"saved": 0, "duplicate": 0, "skipped_permanent": 1}


def test_blank_native_falls_back_to_latest_scope_session(engram_db_dir):
    sid = store.create_session(scope_key=SCOPE)
    res = store.save_messages_batch([_rec("u-1", "hello", native="")], SCOPE)
    assert res["saved"] == 1
    assert _messages(engram_db_dir)[0][1] == sid


def test_locked_database_raises(engram_db_dir, monkeypatch):
    store.resolve_session_id_by_native("n1", SCOPE)
    db = str(Path(engram_db_dir) / "engram.db")

    def short_timeout(*a, **k):
        conn = sqlite3.connect(db, timeout=0.05)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr(store, "get_connection", short_timeout)
    holder = sqlite3.connect(db)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            store.save_messages_batch([_rec("u-1", "hello")], SCOPE)
    finally:
        holder.rollback()
        holder.close()
    assert _messages(engram_db_dir) == []


def test_conversion_matches_live_path(engram_db_dir):
    """messages 는 sanitize(4000), 아카이브는 redact 만 - recovery 의 live_message_text 와 같아야 한다."""
    from core.memory.transcript_capture import redact_secrets

    raw = "token=abcdef123456789 " + ("가" * 5000)
    redacted = redact_secrets(raw)
    store.save_messages_batch([_rec("u-1", redacted)], SCOPE)
    assert _messages(engram_db_dir)[0][3] == live_message_text(raw)
    assert _archive_rows(engram_db_dir)[0][3] == redacted
    assert len(_archive_rows(engram_db_dir)[0][3]) > 4000


def test_empty_records_is_noop(engram_db_dir):
    assert store.save_messages_batch([], SCOPE) == {"saved": 0, "duplicate": 0, "skipped_permanent": 0}

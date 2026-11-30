"""transcript 에서 누락된 사용자 턴을 되살리는 복구 엔진 검증. 전부 임시 디렉터리에서만 돈다."""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from core.memory import transcript_recovery as rec
from core.storage import archive
from core.storage import db as storage_db

NATIVE = "11111111-2222-3333-4444-555555555555"


@pytest.fixture()
def env(tmp_path):
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    storage_db.initialize_db(db_dir)
    archive._initialized_dirs.clear()
    claude_home = tmp_path / "claude"
    (claude_home / "projects" / "proj").mkdir(parents=True)
    return {"db": db_dir, "root": claude_home / "projects", "proj": claude_home / "projects" / "proj"}


def _conn(db_dir):
    c = sqlite3.connect(str(db_dir / "engram.db"))
    c.row_factory = sqlite3.Row
    return c


def add_session(env, native=NATIVE, scope="overlay", ended=False):
    c = _conn(env["db"])
    with c:
        cur = c.execute(
            "INSERT INTO sessions (scope_key, native_session_id, ended_at) VALUES (?,?,?)",
            (scope, native, "2026-11-20 10:00:00" if ended else None))
    sid = cur.lastrowid
    c.close()
    return sid


def add_msg(env, sid, role, content, uuid=None, ts=None):
    c = _conn(env["db"])
    with c:
        if ts:
            cur = c.execute(
                "INSERT INTO messages (session_id, role, content, timestamp, source_uuid) VALUES (?,?,?,?,?)",
                (sid, role, content, ts, uuid))
        else:
            cur = c.execute(
                "INSERT INTO messages (session_id, role, content, source_uuid) VALUES (?,?,?,?)",
                (sid, role, content, uuid))
    mid = cur.lastrowid
    c.close()
    return mid


def rows(env, sid):
    c = _conn(env["db"])
    out = [dict(r) for r in c.execute(
        "SELECT id, role, content, source_uuid FROM messages WHERE session_id=? ORDER BY id", (sid,))]
    c.close()
    return out


def set_checkpoint(env, sid, w):
    c = _conn(env["db"])
    with c:
        c.execute("INSERT INTO session_checkpoints(session_id,last_message_id,checkpoint_id) VALUES(?,?,?)",
                  (sid, w, "cp-test"))
    c.close()


def watermark(env, sid):
    c = _conn(env["db"])
    r = c.execute("SELECT last_message_id FROM session_checkpoints WHERE session_id=?", (sid,)).fetchone()
    c.close()
    return r[0] if r else None


def line(role, text, uuid, minute, kind="list", native=NATIVE):
    ts = "2026-11-20T01:%02d:00.000Z" % minute
    base = {"uuid": uuid, "sessionId": native, "timestamp": ts, "cwd": "C:/work"}
    if role == "user":
        content = [{"type": "text", "text": text}] if kind == "list" else text
        base.update(type="user", promptSource="sdk" if kind == "list" else "typed",
                    message={"role": "user", "content": content})
        if kind == "string":
            base["origin"] = {"kind": "human"}
    else:
        base.update(type="assistant", message={"role": "assistant", "content": [{"type": "text", "text": text}]})
    return json.dumps(base, ensure_ascii=False)


def write_transcript(env, lines, name="t.jsonl"):
    (env["proj"] / name).write_text(chr(10).join(lines) + chr(10), encoding="utf-8")


def standard_transcript(env, kinds=None):
    kinds = kinds or {}
    lines = []
    for i in (1, 2, 3):
        lines.append(line("user", "질문 %d" % i, "u%d" % i, i * 2, kind=kinds.get(i, "list")))
        lines.append(line("assistant", "답변 %d" % i, "a%d" % i, i * 2 + 1))
    write_transcript(env, lines)


def run_apply(env, **kw):
    plan = rec.build_plan(env["db"], env["root"], **kw)
    result = rec.apply_plan(env["db"], plan)
    return plan, result


def contents(env, sid):
    return [r["content"] for r in rows(env, sid)]


def test_session_with_zero_user_messages_is_recovered(env):
    sid = add_session(env)
    for i in (1, 2, 3):
        add_msg(env, sid, "assistant", "답변 %d" % i)
    standard_transcript(env)

    plan = rec.build_plan(env["db"], env["root"])
    sp = plan.sessions[0]
    assert (sp.existing_user, sp.existing_assistant, sp.recover_n, sp.recover_user) == (0, 3, 3, 3)

    plan, result = run_apply(env)
    assert contents(env, sid) == ["질문 1", "답변 1", "질문 2", "답변 2", "질문 3", "답변 3"]
    assert [r["source_uuid"] for r in rows(env, sid)] == ["u1", "a1", "u2", "a2", "u3", "a3"]
    ver = rec.verify(env["db"], env["root"], plan, result)
    assert ver["ok"], ver["problems"]
    assert ver["inversions"] == 0


def test_checkpointed_session_watermark_is_remapped(env):
    sid = add_session(env)
    ids = [add_msg(env, sid, "assistant", "답변 %d" % i) for i in (1, 2, 3)]
    set_checkpoint(env, sid, ids[1])  # 답변 2 까지 체크포인트됨
    standard_transcript(env)

    run_apply(env)
    new_w = watermark(env, sid)
    by_id = {r["id"]: r["content"] for r in rows(env, sid)}
    assert by_id[new_w] == "답변 2"
    after = [r["content"] for r in rows(env, sid) if r["id"] > new_w]
    assert after == ["질문 3", "답변 3"]


def test_rerun_is_idempotent_and_ids_do_not_change(env):
    sid = add_session(env)
    for i in (1, 2, 3):
        add_msg(env, sid, "assistant", "답변 %d" % i)
    standard_transcript(env)
    run_apply(env)
    before = rows(env, sid)

    plan2 = rec.build_plan(env["db"], env["root"])
    assert plan2.totals()["recover"] == plan2.totals()["reorder"] == plan2.totals()["tag"] == 0
    assert plan2.todo() == []
    rec.apply_plan(env["db"], plan2)
    assert rows(env, sid) == before


def test_session_mixed_with_typed_string_users(env):
    sid = add_session(env)
    # live 가 이미 문자열 user 를 잡아 둔 세션(uuid 없음).
    add_msg(env, sid, "user", "질문 2")
    add_msg(env, sid, "assistant", "답변 1")
    add_msg(env, sid, "assistant", "답변 2")
    standard_transcript(env, kinds={2: "string"})

    plan, _ = run_apply(env)
    assert plan.sessions[0].recover_n == 3  # 질문 1, 질문 3, 답변 3
    texts = contents(env, sid)
    assert texts.count("질문 2") == 1
    assert texts == ["질문 1", "답변 1", "질문 2", "답변 2", "질문 3", "답변 3"]


def test_existing_duplicate_rows_keep_uuid_on_first_only(env):
    sid = add_session(env)
    add_msg(env, sid, "assistant", "답변 1")
    add_msg(env, sid, "assistant", "답변 1")
    standard_transcript(env)

    plan, _ = run_apply(env)
    assert plan.sessions[0].duplicate_n == 1
    a1 = [r for r in rows(env, sid) if r["content"] == "답변 1"]
    assert len(a1) == 2
    assert [bool(r["source_uuid"]) for r in a1] == [True, False]
    assert a1[0]["source_uuid"] == "a1"


def test_processing_claim_session_is_skipped(env):
    sid = add_session(env)
    for i in (1, 2, 3):
        add_msg(env, sid, "assistant", "답변 %d" % i)
    c = _conn(env["db"])
    with c:
        c.execute("INSERT INTO session_checkpoint_claims(session_id,last_message_id,claim_id,status,claimed_at) "
                  "VALUES (?,?,?,?,?)", (sid, 3, "c1", "processing", 1.0))
    c.close()
    standard_transcript(env)
    before = rows(env, sid)

    plan, result = run_apply(env)
    assert plan.sessions[0].status == "skipped_processing"
    assert result["sessions"] == []
    assert rows(env, sid) == before


def test_closed_session_is_included(env):
    sid = add_session(env, ended=True)
    for i in (1, 2, 3):
        add_msg(env, sid, "assistant", "답변 %d" % i)
    standard_transcript(env)
    plan, _ = run_apply(env)
    assert plan.sessions[0].open is False
    assert plan.sessions[0].public()["state"] == "closed"
    assert contents(env, sid).count("질문 1") == 1


def test_completed_claims_are_remapped_and_failed_ones_dropped(env):
    sid = add_session(env)
    ids = [add_msg(env, sid, "assistant", "답변 %d" % i) for i in (1, 2, 3)]
    set_checkpoint(env, sid, ids[1])
    c = _conn(env["db"])
    with c:
        c.execute("INSERT INTO session_checkpoint_claims VALUES (?,?,?,?,?)", (sid, ids[1], "c1", "completed", 1.0))
        c.execute("INSERT INTO session_checkpoint_claims VALUES (?,?,?,?,?)", (sid, ids[2], "c2", "failed", 1.0))
    c.close()
    standard_transcript(env)
    run_apply(env)
    new_w = watermark(env, sid)
    c = _conn(env["db"])
    claims = [(r["last_message_id"], r["status"]) for r in c.execute(
        "SELECT last_message_id, status FROM session_checkpoint_claims WHERE session_id=?", (sid,))]
    c.close()
    assert claims == [(new_w, "completed")]


def test_archive_write_is_idempotent_and_ids_are_not_rewritten(env):
    sid = add_session(env)
    for i in (1, 2, 3):
        add_msg(env, sid, "assistant", "답변 %d" % i)
    standard_transcript(env)
    archive.initialize_archive(env["db"])
    archive.append_turn(sid, "assistant", "먼저 있던 턴", scope_key="overlay", db_dir=env["db"],
                        source_uuid="pre-existing")
    plan, _ = run_apply(env)
    again = rec._apply_archive(env["db"], plan)
    assert again == {"inserted": 0, "ignored": 3}  # apply_plan 이 이미 3건 넣었다

    conn = archive.get_archive_connection(env["db"])
    got = conn.execute("SELECT id, session_id, role, source_uuid, project_key FROM turns ORDER BY id").fetchall()
    conn.close()
    assert got[0]["source_uuid"] == "pre-existing" and got[0]["id"] == 1
    recovered = [r for r in got if r["source_uuid"] in ("u1", "u2", "u3")]
    assert len(recovered) == 3
    assert all(r["session_id"] == sid and r["role"] == "user" for r in recovered)
    assert all(r["project_key"] for r in recovered)


def test_unmapped_turns_go_to_archive_only_and_are_reported(env):
    sid = add_session(env)  # 메시지가 하나도 없는 세션 - 매칭 행이 없어 배정 불가
    standard_transcript(env)
    plan, _ = run_apply(env)
    assert plan.totals()["unmapped"] == 6
    assert plan.sessions[0].unmapped_n == 6
    assert rows(env, sid) == []
    conn = archive.get_archive_connection(env["db"])
    got = conn.execute("SELECT session_id, source_uuid FROM turns").fetchall()
    conn.close()
    assert len(got) == 6 and all(r["session_id"] is None for r in got)


def test_live_appended_reverse_order_rows_are_reordered(env):
    sid = add_session(env)
    # live 가 뒤늦게 앞 턴을 뒤에 붙인 상태: 답변 2 가 먼저, 답변 1 이 나중.
    add_msg(env, sid, "assistant", "답변 2", uuid="a2")
    add_msg(env, sid, "assistant", "답변 1", uuid="a1")
    standard_transcript(env)

    plan, result = run_apply(env)
    assert plan.sessions[0].reorder_n > 0
    assert contents(env, sid) == ["질문 1", "답변 1", "질문 2", "답변 2", "질문 3", "답변 3"]
    assert rec.verify(env["db"], env["root"], plan, result)["ok"]


def test_unmatched_existing_rows_stay_after_their_previous_neighbor(env):
    sid = add_session(env)
    add_msg(env, sid, "assistant", "답변 1")
    add_msg(env, sid, "assistant", "직접 저장한 메모")
    add_msg(env, sid, "assistant", "답변 2")
    standard_transcript(env)
    run_apply(env)
    texts = contents(env, sid)
    assert texts.index("직접 저장한 메모") == texts.index("답변 1") + 1


def test_report_has_no_message_bodies(env):
    sid = add_session(env)
    add_msg(env, sid, "assistant", "답변 1")
    standard_transcript(env)
    plan = rec.build_plan(env["db"], env["root"])
    blob = json.dumps(plan.report(), ensure_ascii=False)
    for needle in ("질문", "답변"):
        assert needle not in blob
    assert "session_id" in blob


def test_recovered_text_is_masked_like_the_live_path(env):
    sid = add_session(env)
    add_msg(env, sid, "assistant", "답변 1")
    secret = "메일은 hong.gildong@example.com 이고 전화는 010-1234-5678 이야"
    write_transcript(env, [line("user", secret, "ux", 1), line("assistant", "답변 1", "a1", 2)])
    run_apply(env)
    got = " ".join(contents(env, sid))
    assert "hong.gildong@example.com" not in got and "010-1234-5678" not in got
    assert "[REDACTED_EMAIL]" in got and "[REDACTED_PHONE]" in got
    conn = archive.get_archive_connection(env["db"])
    arch = " ".join(r["content"] for r in conn.execute("SELECT content FROM turns"))
    conn.close()
    assert "hong.gildong@example.com" not in arch and "010-1234-5678" not in arch


def test_masked_existing_row_still_matches_its_transcript_turn(env):
    sid = add_session(env)
    secret = "메일은 hong.gildong@example.com 이야"
    add_msg(env, sid, "user", rec.live_message_text(secret))  # live 가 저장한 형태
    write_transcript(env, [line("user", secret, "ux", 1)])
    plan = rec.build_plan(env["db"], env["root"])
    assert plan.sessions[0].recover_n == 0 and plan.sessions[0].tag_n == 1


def test_dry_run_does_not_touch_the_database(env):
    sid = add_session(env)
    add_msg(env, sid, "assistant", "답변 1")
    standard_transcript(env)
    path = env["db"] / "engram.db"
    h = hashlib.sha256(path.read_bytes()).hexdigest()
    rec.build_plan(env["db"], env["root"])
    assert hashlib.sha256(path.read_bytes()).hexdigest() == h
    assert not (env["db"] / "archive.db").exists()


def test_sessions_without_transcript_are_flagged_and_untouched(env):
    sid = add_session(env, native="no-such-native-id")
    add_msg(env, sid, "assistant", "혼자")
    standard_transcript(env)
    plan = rec.build_plan(env["db"], env["root"])
    assert plan.sessions[0].transcript_found is False
    assert plan.sessions[0].status == "no_transcript"
    assert plan.totals()["no_transcript"] == 1


def test_two_sessions_same_native_get_next_matching_rows_session(env):
    s1 = add_session(env)
    s2 = add_session(env)
    add_msg(env, s1, "assistant", "답변 1")
    add_msg(env, s2, "assistant", "답변 3")
    standard_transcript(env)
    run_apply(env)
    # 질문 1 은 다음 매칭 행(답변 1)의 세션, 질문 2/답변 2 는 다음 매칭 행(답변 3)의 세션.
    assert contents(env, s1) == ["질문 1", "답변 1"]
    assert contents(env, s2) == ["질문 2", "답변 2", "질문 3", "답변 3"]


def test_preflight_refuses_when_overlay_is_alive_or_disk_is_short(env, tmp_path):
    ok = rec.preflight(env["db"], tmp_path / "bk", port_probe=lambda p: False, process_probe=lambda: False)
    assert ok["ok"], ok
    live = rec.preflight(env["db"], tmp_path / "bk", port_probe=lambda p: True, process_probe=lambda: False)
    assert not live["ok"] and "17384" in live["problems"][0]
    proc = rec.preflight(env["db"], tmp_path / "bk", port_probe=lambda p: False, process_probe=lambda: True)
    assert not proc["ok"]


def test_backup_is_a_verified_copy(env, tmp_path):
    add_msg(env, add_session(env), "assistant", "답변 1")
    out = rec.backup(env["db"], tmp_path / "bk")
    assert out["files"]["engram.db"]["quick_check"] == "ok"
    c = sqlite3.connect(str(tmp_path / "bk" / "engram.db"))
    assert c.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    c.close()


def test_cli_dry_run_prints_paths_and_writes_bodyless_json(env, tmp_path, capsys):
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "dev" / "recover_transcript_user_turns.py"
    spec = importlib.util.spec_from_file_location("recover_cli", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sid = add_session(env)
    add_msg(env, sid, "assistant", "답변 1")
    standard_transcript(env)
    out_json = tmp_path / "report.json"
    code = mod.main(["--db-dir", str(env["db"]), "--claude-home", str(env["root"].parent),
                     "--json-out", str(out_json)])
    assert code == 0
    printed = capsys.readouterr().out
    assert str(env["db"].resolve()) in printed and "dry-run" in printed
    assert "질문" not in printed and "답변" not in printed
    assert "질문" not in out_json.read_text(encoding="utf-8")
    assert len(rows(env, sid)) == 1  # dry-run 은 아무것도 쓰지 않는다

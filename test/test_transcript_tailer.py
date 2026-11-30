"""TranscriptTailer: 여러 파일 동시 추적, 재시작 이어읽기, 바이트 정확 offset, 오류 처리."""

import json
import os
import time
from pathlib import Path

import pytest

from core.memory import transcript_tailer as tt
from core.memory.capture_state import CaptureState
from core.memory.transcript_capture import (
    _claude_dir_name,
    engram_oneshot_cwd,
    read_new_lines_bin,
    scan_transcripts,
)
from core.observability import liveness


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, secs):
        self.t += secs


def user_line(uuid, text, session="s1"):
    obj = {"type": "user", "uuid": uuid, "timestamp": "2026-11-27T01:00:00.000Z",
           "sessionId": session, "cwd": "C:/work", "promptSource": "typed",
           "message": {"content": text}}
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def append(path, data):
    with open(path, "ab") as f:
        f.write(data)


class Sink:
    def __init__(self):
        self.records = []
        self.calls = 0
        self.fail = 0
        self.result = None

    def __call__(self, records):
        self.calls += 1
        if self.fail:
            self.fail -= 1
            raise OSError("sink down")
        self.records.extend(records)
        if self.result is not None:
            return self.result
        return {"saved": len(records), "duplicate": 0, "skipped_permanent": 0}

    @property
    def uuids(self):
        return [r["uuid"] for r in self.records]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    liveness.reset()
    monkeypatch.setattr(tt, "Observer", None)  # 기본은 polling, watchdog 테스트만 따로
    yield
    liveness.reset()


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "claude"
    (h / "projects" / "proj-a").mkdir(parents=True)
    (h / "projects" / "proj-b").mkdir(parents=True)
    return h


def make(home, tmp_path, sink, clock=None, **kw):
    kw.setdefault("poll_secs", 1)
    kw.setdefault("full_scan_secs", 1)
    return tt.TranscriptTailer(home, sink, tmp_path / "state" / "cap.json",
                               clock=clock or Clock(), **kw)


def bootstrapped(home, tmp_path, sink, clock=None, **kw):
    """빈 상태에서 첫 주기(부트스트랩)를 지난 tailer."""
    t = make(home, tmp_path, sink, clock, **kw)
    t.poll_once(force_full=True)
    return t


def test_two_files_alternating_appends_are_all_captured(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    b = home / "projects" / "proj-b" / "b.jsonl"
    a.write_bytes(b"")
    b.write_bytes(b"")
    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    expected = []
    for i in range(6):
        target, name = (a, "a") if i % 2 == 0 else (b, "b")
        uid = "%s-%d" % (name, i)
        append(target, user_line(uid, "hello %d" % i, session=name))
        expected.append(uid)
        clock.advance(2)
        t.poll_once(force_full=True)
    assert sink.uuids == expected


def test_resume_after_restart_reads_only_new_lines(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink1, clock = Sink(), Clock()
    t1 = bootstrapped(home, tmp_path, sink1, clock)
    append(a, user_line("u-1", "one"))
    append(a, user_line("u-2", "two"))
    clock.advance(2)
    t1.poll_once(force_full=True)
    t1.state.save(force=True)
    assert sink1.uuids == ["u-1", "u-2"]

    append(a, user_line("u-3", "three"))
    sink2 = Sink()
    t2 = make(home, tmp_path, sink2, Clock())
    t2.poll_once(force_full=True)
    assert sink2.uuids == ["u-3"]


def test_incomplete_line_is_held_until_newline(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    line = user_line("u-1", "partial")
    append(a, line[:-10])
    clock.advance(2)
    t.poll_once(force_full=True)
    assert sink.records == []
    append(a, line[-10:])
    clock.advance(2)
    t.poll_once(force_full=True)
    assert sink.uuids == ["u-1"]
    clock.advance(2)
    t.poll_once(force_full=True)
    assert sink.uuids == ["u-1"]  # 다시 읽어도 늘지 않는다


def test_read_new_lines_bin_offsets_are_byte_exact(tmp_path):
    p = tmp_path / "x.jsonl"
    data = (b"first \xed\x95\x9c\xea\xb8\x80\r\n"      # 한글 + CRLF
            b"bad \xff\xfe bytes\n"                    # 잘못된 UTF-8
            b"\n"                                      # 빈 줄
            b"tail-without-newline")
    p.write_bytes(data)
    off, lines = read_new_lines_bin(p, 0, 1024)
    assert lines == ["first 한글", "bad \ufffd\ufffd bytes"]
    assert off == data.index(b"tail-without-newline")  # 바이트 위치
    append(p, b"\n")
    off2, lines2 = read_new_lines_bin(p, off, 1024)
    assert lines2 == ["tail-without-newline"]
    assert off2 == len(data) + 1
    assert read_new_lines_bin(p, off2, 1024) == (off2, [])


def test_read_new_lines_bin_small_buffer_and_long_line(tmp_path):
    p = tmp_path / "x.jsonl"
    long_line = b"x" * 100 + b"\n"
    p.write_bytes(b"a\n" + long_line + b"b\n")
    off, lines = read_new_lines_bin(p, 0, 4)  # 버퍼보다 긴 줄도 멈추지 않는다
    assert lines == ["a"] or lines == ["a", "x" * 100]
    total = list(lines)
    while off < p.stat().st_size:
        off, more = read_new_lines_bin(p, off, 4)
        total += more
    assert total == ["a", "x" * 100, "b"]


def test_read_new_lines_bin_shrunk_file_resets_to_zero(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_bytes(b"one\ntwo\n")
    off, _ = read_new_lines_bin(p, 0, 1024)
    p.write_bytes(b"x\n")
    off2, lines = read_new_lines_bin(p, off, 1024)
    assert lines == ["x"] and off2 == 2


def test_file_replaced_with_new_inode_is_reread_from_zero(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    append(a, user_line("old-1", "old"))
    clock.advance(2)
    t.poll_once(force_full=True)
    assert sink.uuids == ["old-1"]
    assert t.state.get(a)["ino"] != 0  # 신원을 기록해 뒀다

    repl = a.with_name("a.jsonl.new")
    repl.write_bytes(user_line("new-1", "n1") + user_line("new-2", "n2") + user_line("new-3", "n3"))
    os.replace(repl, a)
    clock.advance(2)
    t.poll_once(force_full=True)
    assert sink.uuids == ["old-1", "new-1", "new-2", "new-3"]


def test_shrunk_file_is_reread_from_zero(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    append(a, user_line("old-1", "a long first message " * 5))
    clock.advance(2)
    t.poll_once(force_full=True)
    a.write_bytes(user_line("new-1", "s"))  # 같은 inode 로 잘라 다시 씀, 더 작다
    assert a.stat().st_size < t.state.offset(a)
    clock.advance(2)
    t.poll_once(force_full=True)
    assert sink.uuids == ["old-1", "new-1"]


def test_transient_sink_error_keeps_offset_and_retries_with_backoff(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    b = home / "projects" / "proj-b" / "b.jsonl"
    a.write_bytes(b"")
    b.write_bytes(b"")
    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    before = t.state.offset(a)
    append(a, user_line("a-1", "fails first"))
    sink.fail = 1
    clock.advance(1)
    assert t.poll_once(force_full=True) is False
    assert t.state.offset(a) == before            # 전진하지 않았다
    snap = liveness.snapshot("capture")
    assert snap["consecutive_failures"] == 1

    # 다른 파일은 그 사이에도 계속 간다.
    append(b, user_line("b-1", "other file"))
    clock.advance(0.5)                            # 백오프(2초) 안
    t.poll_once(force_full=True)
    assert "b-1" in sink.uuids and "a-1" not in sink.uuids

    clock.advance(3)                              # 백오프 끝
    assert t.poll_once(force_full=True) is True
    assert sink.uuids.count("a-1") == 1
    assert t.state.offset(a) == a.stat().st_size
    assert liveness.snapshot("capture")["consecutive_failures"] == 0


class PoisonSink(Sink):
    """poison 집합에 든 uuid 가 배치에 하나라도 있으면 통째로 실패한다(저장 전에)."""

    def __init__(self, poison):
        super().__init__()
        self.poison = set(poison)

    def __call__(self, records):
        if any(r["uuid"] in self.poison for r in records):
            self.calls += 1
            raise ValueError("cannot save")
        return super().__call__(records)


def test_poison_record_is_skipped_after_five_failures(home, tmp_path, caplog):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = PoisonSink({"bad"}), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    append(a, user_line("g1", "good before"))
    append(a, user_line("bad", "SECRET-CONTENT-XYZ"))
    append(a, user_line("g2", "good after"))
    before = t.state.offset(a)
    for _ in range(5):
        clock.advance(70)
        assert t.poll_once(force_full=True) is False
        assert t.state.offset(a) == before        # 아직 전진 없음
    assert sink.uuids == [] and t.poison_skipped == 0
    clock.advance(70)
    with caplog.at_level("WARNING"):
        assert t.poll_once(force_full=True) is True
    assert sink.uuids == ["g1", "g2"]
    assert t.poison_skipped == 1
    assert t.state.offset(a) == a.stat().st_size
    assert liveness.snapshot("capture")["detail"]["poison_skipped"] == 1
    assert "bad" in caplog.text and "SECRET-CONTENT-XYZ" not in caplog.text
    assert "줄 2" in caplog.text
    # 이후 새 줄은 정상 경로로 저장된다.
    append(a, user_line("g3", "later"))
    clock.advance(70)
    t.poll_once(force_full=True)
    assert sink.uuids == ["g1", "g2", "g3"]


def test_sink_outage_during_per_record_mode_does_not_skip_good_records(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    for i in range(3):
        append(a, user_line("r%d" % i, "x"))
    sink.fail = 5 + 100                            # 장기 장애(레코드 문제가 아님)
    for _ in range(8):
        clock.advance(70)
        t.poll_once(force_full=True)
    assert t.poison_skipped == 0                   # 환경 오류는 레코드를 하나도 버리지 않는다
    sink.fail = 0
    clock.advance(70)
    t.poll_once(force_full=True)
    assert sink.uuids == ["r0", "r1", "r2"]


class ErrSink(Sink):
    """fail 횟수 동안 지정한 예외를 던진다."""

    def __init__(self, exc):
        super().__init__()
        self.exc = exc

    def __call__(self, records):
        if self.fail:
            self.fail -= 1
            self.calls += 1
            raise self.exc
        return super().__call__(records)


def test_locked_db_outage_skips_nothing_and_saves_once_cleared(home, tmp_path):
    import sqlite3
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = ErrSink(sqlite3.OperationalError("database is locked")), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    for i in range(3):
        append(a, user_line("r%d" % i, "x"))
    sink.fail = 10 ** 6
    for _ in range(12):                            # 5회 임계값을 훨씬 넘긴다
        clock.advance(70)
        assert t.poll_once(force_full=True) is False
    assert t.poison_skipped == 0 and sink.uuids == []
    sink.fail = 0
    clock.advance(70)
    assert t.poll_once(force_full=True) is True
    assert sink.uuids == ["r0", "r1", "r2"]
    assert t.poison_skipped == 0


@pytest.mark.parametrize("exc", [OSError("disk I/O error"), TimeoutError("t"), ConnectionError("c")])
def test_environmental_errors_are_never_record_specific(exc):
    assert tt._is_record_specific_error(exc) is False


def test_record_specific_error_classification():
    import sqlite3
    for exc in (UnicodeEncodeError("utf-8", "x", 0, 1, "surrogate"), ValueError("v"), TypeError("t"),
                sqlite3.IntegrityError("i"), sqlite3.DataError("d"), sqlite3.InterfaceError("f")):
        assert tt._is_record_specific_error(exc) is True, exc
    for exc in (sqlite3.OperationalError("database is locked"), sqlite3.DatabaseError("x")):
        assert tt._is_record_specific_error(exc) is False, exc
    perm = RuntimeError("explicit")
    perm.permanent = True
    assert tt._is_record_specific_error(perm) is True


def test_file_failing_longer_than_stale_after_makes_capture_stale(home, tmp_path, monkeypatch, caplog):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = Sink(), Clock()
    base = time.time() - clock.t
    monkeypatch.setattr(liveness, "_now", lambda: base + clock.t)
    t = bootstrapped(home, tmp_path, sink, clock, stale_after_secs=100)
    append(a, user_line("a-1", "x"))
    sink.fail = 10 ** 6
    with caplog.at_level("WARNING"):
        for _ in range(3):                         # 백오프 때문에 일부 주기는 새 오류가 없다
            clock.advance(40)
            t.poll_once(force_full=True)
    snap = liveness.snapshot("capture")
    assert snap["stale"] is True
    assert snap["detail"]["failing_files"] == 1
    assert snap["detail"]["oldest_failure_age"] == 80   # 최초 실패(t+40)부터 t+120 까지
    assert "정체" in caplog.text


def test_transient_failure_that_recovers_is_neither_skipped_nor_stale(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    append(a, user_line("a-1", "x"))
    sink.fail = 3
    for _ in range(4):
        clock.advance(70)
        t.poll_once(force_full=True)
    assert sink.uuids == ["a-1"]
    assert t.poison_skipped == 0
    snap = liveness.snapshot("capture")
    assert snap["stale"] is False
    assert snap["detail"]["failing_files"] == 0
    assert snap["detail"]["oldest_failure_age"] == 0


def test_permanent_error_is_skipped_and_offset_advances(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    sink.result = {"saved": 0, "duplicate": 0, "skipped_permanent": 1}
    append(a, user_line("a-1", "no session"))
    clock.advance(2)
    assert t.poll_once(force_full=True) is True
    assert t.state.offset(a) == a.stat().st_size
    assert t.skipped_permanent == 1
    clock.advance(2)
    t.poll_once(force_full=True)
    assert sink.calls == 1  # 다시 보내지 않는다


def test_first_start_bootstraps_existing_files_at_current_size(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(user_line("old-1", "history") + user_line("old-2", "history"))
    sink, clock = Sink(), Clock()
    t = make(home, tmp_path, sink, clock)
    assert t.state.needs_bootstrap is True
    t.poll_once(force_full=True)
    assert sink.calls == 0
    assert t.state.offset(a) == a.stat().st_size
    assert t.state.bootstrapped_at
    state_file = tmp_path / "state" / "cap.json"
    assert json.loads(state_file.read_text(encoding="utf-8"))["bootstrapped_at"]

    # 부트스트랩 뒤에 처음 보는 파일은 0 부터 읽는다.
    c = home / "projects" / "proj-b" / "c.jsonl"
    c.write_bytes(user_line("new-1", "brand new"))
    clock.advance(2)
    t.poll_once(force_full=True)
    assert sink.uuids == ["new-1"]


def test_vanished_files_are_removed_from_state(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    assert t.state.get(a) is not None
    a.unlink()
    clock.advance(2)
    t.poll_once(force_full=True)
    assert t.state.get(a) is None


def test_state_file_is_written_atomically_and_only_when_changed(tmp_path):
    p = tmp_path / "state" / "cap.json"
    st = CaptureState(p)
    assert st.needs_bootstrap is True
    assert st.save() is False                 # 바뀐 게 없으면 쓰지 않는다
    st.update("x.jsonl", 5, size=5, mtime_ns=1)
    assert st.save() is True
    assert st.save() is False
    assert not p.with_name(p.name + ".tmp").exists()
    again = CaptureState(p)
    assert again.offset("x.jsonl") == 5 and again.needs_bootstrap is False
    p.write_text("not json at all", encoding="utf-8")
    broken = CaptureState(p)                  # 깨진 파일은 부트스트랩으로 시작
    assert broken.needs_bootstrap is True


def test_internal_oneshot_project_is_excluded(home, tmp_path):
    internal = home / "projects" / _claude_dir_name(engram_oneshot_cwd())
    internal.mkdir(parents=True)
    (internal / "oneshot.jsonl").write_bytes(b"")
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    names = sorted(e.path.name for e in scan_transcripts(home))
    assert names == ["a.jsonl"]

    sink, clock = Sink(), Clock()
    t = bootstrapped(home, tmp_path, sink, clock)
    append(internal / "oneshot.jsonl", user_line("int-1", "internal call"))
    append(a, user_line("a-1", "real"))
    t.mark_dirty(internal / "oneshot.jsonl")   # 이벤트로 들어와도 거른다
    clock.advance(2)
    t.poll_once(force_full=True)
    assert sink.uuids == ["a-1"]


def test_only_depth_two_jsonl_is_scanned(home):
    (home / "projects" / "proj-a" / "sub").mkdir()
    (home / "projects" / "proj-a" / "sub" / "deep.jsonl").write_bytes(b"x\n")
    (home / "projects" / "proj-a" / "note.txt").write_bytes(b"x\n")
    (home / "projects" / "top.jsonl").write_bytes(b"x\n")
    (home / "projects" / "proj-a" / "ok.jsonl").write_bytes(b"x\n")
    assert [e.path.name for e in scan_transcripts(home)] == ["ok.jsonl"]


def test_polling_mode_when_watchdog_is_unavailable(home, tmp_path):
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    t = bootstrapped(home, tmp_path, Sink())
    assert t.mode == "polling"
    detail = liveness.snapshot("capture")["detail"]
    assert detail["mode"] == "polling"
    assert detail["tracked_files"] == 1


def test_watchdog_mode_picks_up_changes_without_scan(home, tmp_path, monkeypatch):
    pytest.importorskip("watchdog")
    from watchdog.observers import Observer

    monkeypatch.setattr(tt, "Observer", Observer)
    a = home / "projects" / "proj-a" / "a.jsonl"
    a.write_bytes(b"")
    sink = Sink()
    t = tt.TranscriptTailer(home, sink, tmp_path / "state" / "cap.json",
                            poll_secs=0.2, full_scan_secs=3600, hot_window_secs=0)
    t.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and liveness.snapshot("capture")["detail"].get("mode") != "watchdog":
            time.sleep(0.05)
        assert liveness.snapshot("capture")["detail"]["mode"] == "watchdog"
        append(a, user_line("w-1", "via event"))
        deadline = time.time() + 8
        while time.time() < deadline and "w-1" not in sink.uuids:
            time.sleep(0.05)
        assert sink.uuids == ["w-1"]
    finally:
        t.stop()
    assert t._observer is None
    assert not t._thread.is_alive()

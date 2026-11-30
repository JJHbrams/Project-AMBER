"""core.observability.log_retention 과 그 연결부: 회전, 열린 파일, 정리 규칙, MCP 기동."""

import io
import logging
import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.observability import log_retention as lr
from core.observability import nonblocking_stdio as nbs


def _write(path: Path, size: int, mtime: float | None = None) -> Path:
    path.write_bytes(b"x" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# ── rotate_if_large ──────────────────────────────────────────────────────────


def test_rotate_chain_keeps_backups_and_preserves_big_file(tmp_path):
    log = tmp_path / "a.log"
    log.write_bytes(b"1" * 100)
    assert lr.rotate_if_large(log, 50, 3) is True
    assert not log.exists()
    assert (tmp_path / "a.log.1").read_bytes() == b"1" * 100  # 기존 대형 파일 보존

    for ch in (b"2", b"3", b"4"):
        log.write_bytes(ch * 100)
        assert lr.rotate_if_large(log, 50, 3) is True
    # 최대 3개: .1=최신(4), .2=3, .3=2, 가장 오래된 1 은 밀려났다
    assert (tmp_path / "a.log.1").read_bytes()[:1] == b"4"
    assert (tmp_path / "a.log.2").read_bytes()[:1] == b"3"
    assert (tmp_path / "a.log.3").read_bytes()[:1] == b"2"
    assert not (tmp_path / "a.log.4").exists()
    assert not list(tmp_path.glob("*.rotating"))


def test_rotate_small_or_missing_is_noop(tmp_path):
    log = tmp_path / "a.log"
    assert lr.rotate_if_large(log, 50, 3) is False
    log.write_bytes(b"x" * 10)
    assert lr.rotate_if_large(log, 50, 3) is False
    assert log.exists()


def test_rotate_defers_when_rename_fails(tmp_path):
    log = tmp_path / "a.log"
    (tmp_path / "a.log.1").write_bytes(b"old")
    log.write_bytes(b"x" * 100)
    with mock.patch("os.replace", side_effect=PermissionError("in use")):
        assert lr.rotate_if_large(log, 50, 3) is False  # 예외 없음
    assert log.read_bytes() == b"x" * 100
    assert (tmp_path / "a.log.1").read_bytes() == b"old"  # 체인을 건드리지 않음


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 열린 파일 rename 거부")
def test_rotate_defers_when_other_handle_has_file_open(tmp_path):
    import ctypes
    from ctypes import wintypes

    log = tmp_path / "a.log"
    log.write_bytes(b"x" * 100)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    # FILE_SHARE_READ|WRITE (DELETE 없음): 다른 로거가 연 것과 같은 조건
    handle = k32.CreateFileW(str(log), 0x80000000 | 0x40000000, 3, None, 3, 0x80, None)
    assert handle not in (None, wintypes.HANDLE(-1).value)
    try:
        assert lr.rotate_if_large(log, 50, 3) is False
        assert log.exists() and not (tmp_path / "a.log.1").exists()
        # copy-truncate 는 열려 있어도 동작한다
        assert lr.copy_truncate(log, 3, 50) is True
        assert log.stat().st_size == 0
        assert (tmp_path / "a.log.1").read_bytes() == b"x" * 100
    finally:
        k32.CloseHandle(handle)


def test_copy_truncate_with_open_writer_keeps_writing(tmp_path):
    log = tmp_path / "a.log"
    with open(log, "ab") as writer:
        writer.write(b"y" * 100)
        writer.flush()
        assert lr.copy_truncate(log, 2, 50) is True
        assert log.stat().st_size == 0
        writer.write(b"z")
        writer.flush()
    assert (tmp_path / "a.log.1").read_bytes() == b"y" * 100
    assert log.read_bytes().endswith(b"z")


def test_copy_truncate_respects_threshold_and_never_raises(tmp_path):
    log = tmp_path / "a.log"
    log.write_bytes(b"x" * 10)
    assert lr.copy_truncate(log, 2, 50) is False
    assert lr.copy_truncate(tmp_path / "missing.log", 2, 0) is False
    with mock.patch("shutil.copyfile", side_effect=OSError("disk")):
        assert lr.copy_truncate(log, 2, 0) is False
    assert log.read_bytes() == b"x" * 10  # 복사 실패면 자르지 않는다


# ── SafeRotatingFileHandler ──────────────────────────────────────────────────


def _handler_logger(handler):
    lg = logging.Logger("t-" + os.path.basename(handler.baseFilename))
    lg.setLevel(logging.INFO)
    lg.addHandler(handler)
    return lg


def test_handler_rotates_and_preserves_existing_large_file(tmp_path):
    log = tmp_path / "overlay.log"
    log.write_bytes(b"E" * 5000)  # 기존 대형 파일
    handler = lr.SafeRotatingFileHandler(log, 1000, 2)
    lg = _handler_logger(handler)
    lg.info("hello")
    handler.close()
    assert (tmp_path / "overlay.log.1").read_bytes() == b"E" * 5000
    assert "hello" in log.read_text(encoding="utf-8")


def test_handler_defers_then_copy_truncates_when_rename_keeps_failing(tmp_path):
    log = tmp_path / "overlay.log"
    handler = lr.SafeRotatingFileHandler(log, 200, 2)
    handler.CHECK_EVERY = 1
    handler.RETRY_DELAY_SECS = 0.0
    handler.COPY_TRUNCATE_AFTER = 3
    lg = _handler_logger(handler)
    for _ in range(10):
        lg.info("x" * 100)

    with mock.patch.object(lr, "rotate_if_large", return_value=False) as rot:
        for _ in range(6):
            lg.info("y" * 100)  # 예외가 새지 않아야 한다
        assert rot.call_count >= 3
    handler.close()
    assert (tmp_path / "overlay.log.1").exists()  # copy-truncate 로 보존
    assert log.stat().st_size < 1000


def test_handler_never_raises_when_rotation_breaks(tmp_path):
    log = tmp_path / "overlay.log"
    handler = lr.SafeRotatingFileHandler(log, 10, 2)
    handler.CHECK_EVERY = 1
    lg = _handler_logger(handler)
    with mock.patch.object(lr, "rotate_if_large", side_effect=RuntimeError("boom")):
        lg.info("a" * 50)
        lg.info("b" * 50)
    handler.close()
    assert "b" * 50 in log.read_text(encoding="utf-8")


# ── prune_dir ────────────────────────────────────────────────────────────────

DAY = 86400.0


def test_prune_by_age_and_count(tmp_path):
    now = time.time()
    _write(tmp_path / "session-old.log", 10, now - 20 * DAY)
    for i in range(5):
        _write(tmp_path / f"crash-{i}.log", 10, now - 3600 * (i + 1))
    _write(tmp_path / "session-new.log", 10, now - 3600)
    rules = [
        {"pattern": "session-*.log", "max_age_days": 14, "max_count": 200},
        {"pattern": "crash-*.log", "max_age_days": 14, "max_count": 2},
    ]
    removed = {p.name for p in lr.prune_dir(tmp_path, rules, now=now)}
    assert removed == {"session-old.log", "crash-2.log", "crash-3.log", "crash-4.log"}
    assert {p.name for p in tmp_path.iterdir() if p.is_file()} == {"session-new.log", "crash-0.log", "crash-1.log"}


def test_prune_excludes_and_skips_recent(tmp_path):
    now = time.time()
    _write(tmp_path / "remote-audit.jsonl", 10, now - 100 * DAY)
    _write(tmp_path / "remote-provision-x.json", 10, now - 100 * DAY)
    _write(tmp_path / "session-recent.log", 10, now - 60)  # 10분 이내
    _write(tmp_path / "session-old.log", 10, now - 100 * DAY)
    rules = [{"pattern": "session-*.log", "max_age_days": 1, "max_count": 0}]
    removed = {p.name for p in lr.prune_dir(
        tmp_path, rules, exclude=["remote-audit.jsonl", "remote-provision-*"], total_cap=1, now=now)}
    assert removed == {"session-old.log"}
    assert (tmp_path / "remote-audit.jsonl").exists()
    assert (tmp_path / "remote-provision-x.json").exists()
    assert (tmp_path / "session-recent.log").exists()


def test_prune_total_cap_removes_oldest_first_but_not_excluded(tmp_path):
    now = time.time()
    _write(tmp_path / "remote-audit.jsonl", 500, now - 50 * DAY)
    _write(tmp_path / "a.log", 400, now - 4 * 3600)
    _write(tmp_path / "b.log", 400, now - 3 * 3600)
    _write(tmp_path / "c.log", 400, now - 2 * 3600)
    removed = [p.name for p in lr.prune_dir(
        tmp_path, [], exclude=["remote-audit.jsonl"], total_cap=1300, now=now)]
    assert removed == ["a.log"]  # 1700 -> 1300 에서 멈춘다
    assert (tmp_path / "remote-audit.jsonl").exists()


def test_prune_never_raises(tmp_path):
    assert lr.prune_dir(tmp_path / "missing", [{"pattern": "*"}]) == []
    _write(tmp_path / "session-a.log", 10, time.time() - 30 * DAY)
    with mock.patch.object(Path, "unlink", side_effect=PermissionError("locked")):
        assert lr.prune_dir(tmp_path, [{"pattern": "session-*.log", "max_age_days": 1}]) == []
    assert lr.prune_dir(tmp_path, [{"pattern": "session-*.log", "max_age_days": "bad"}]) == []


def test_retention_settings_defaults_and_overrides():
    d = lr.retention_settings()
    assert d["mcp_log_max_mb"] == 20 and d["mcp_log_backups"] == 3
    assert d["overlay_log_max_mb"] == 10 and d["logs_total_cap_mb"] == 200
    o = lr.retention_settings({"logging": {"retention": {"mcp_log_max_mb": 5, "overlay_log_backups": "x"}}})
    assert o["mcp_log_max_mb"] == 5 and o["overlay_log_backups"] == 5
    assert lr.retention_settings({"logging": None})["mcp_log_max_mb"] == 20


def test_overlay_yaml_declares_retention_defaults():
    import yaml

    with open(os.path.join(ROOT, "config", "overlay.yaml"), encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    r = cfg["logging"]["retention"]
    assert r["mcp_log_max_mb"] == 20 and r["overlay_log_max_mb"] == 10 and r["logs_total_cap_mb"] == 200
    s = lr.retention_settings(cfg)
    assert {x["pattern"] for x in s["rules"]} == {x["pattern"] for x in lr.DEFAULT_RETENTION["rules"]}


# ── nonblocking_stdio 운영 중 copy-truncate ──────────────────────────────────


def test_nonblocking_stdio_copy_truncates_in_operation_and_keeps_writing(tmp_path):
    log = tmp_path / "mcp-http.log"
    fh = open(log, "ab", buffering=0)  # overlay 가 열어 자식이 상속하는 핸들 역할
    out = io.TextIOWrapper(fh, encoding="utf-8", write_through=True)
    core = nbs._Core(1 << 20, out, str(log), 2000, 2)
    core.start()
    try:
        for i in range(60):
            core.enqueue(out, f"line-{i:03d} " + "p" * 50 + "\n")
        core.drain(5)
        deadline = time.time() + 5
        while time.time() < deadline and not (tmp_path / "mcp-http.log.1").exists():
            time.sleep(0.05)
        assert (tmp_path / "mcp-http.log.1").exists()
        assert log.stat().st_size <= 2000 + 200
        core.enqueue(out, "after-truncate\n")
        core.drain(5)
        time.sleep(0.2)
        data = log.read_bytes()
        assert data.rstrip().endswith(b"after-truncate"), (len(data), data[-80:])
        assert b"\x00" not in data  # 포인터가 되감겨 앞이 0 으로 채워지지 않는다
    finally:
        with core._cond:
            core._stop = True
            core._cond.notify_all()
        out.close()


def test_nonblocking_install_reads_env_defaults(monkeypatch):
    nbs._uninstall_for_tests()
    monkeypatch.setenv(nbs.LOG_PATH_ENV, "C:/x/mcp-http.log")
    monkeypatch.setenv(nbs.LOG_MAX_BYTES_ENV, "12345")
    monkeypatch.setenv(nbs.LOG_BACKUPS_ENV, "7")
    out, err = sys.stdout, sys.stderr
    try:
        sys.stdout, sys.stderr = io.StringIO(), io.StringIO()
        assert nbs.install() is True
        core = nbs._core
        assert (core._log_path, core._log_max_bytes, core._log_backups) == ("C:/x/mcp-http.log", 12345, 7)
    finally:
        nbs._uninstall_for_tests()
        sys.stdout, sys.stderr = out, err


def test_nonblocking_default_max_is_20mb():
    assert nbs.DEFAULT_LOG_MAX_BYTES == 20 * 1024 * 1024


# ── overlay 의 MCP 기동: 회전과 핸들 닫기 ────────────────────────────────────


def _prepare_overlay(om, tmp_path, monkeypatch, cfg):
    home = tmp_path / "home"
    (home / ".engram").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(om, "load_cfg", lambda *a, **k: cfg)
    monkeypatch.setattr(om, "_find_mcp_python", lambda: "python")
    monkeypatch.setattr(om, "_find_mcp_script", lambda: tmp_path / "mcp_server.py")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr("core.config.runtime_config.get_db_root_dir", lambda: str(tmp_path / "db"))
    app = om.OverlayApp.__new__(om.OverlayApp)
    app._is_mcp_listener_ready = mock.Mock(return_value=False)
    app._assign_service_child = mock.Mock()
    return home, app


def test_overlay_start_mcp_rotates_before_spawn_and_closes_handle(tmp_path, monkeypatch):
    from overlay import main as om

    cfg = {
        "mcp": {"http_port": 17999, "transport": "streamable-http"},
        "overlay": {"stm_server_port": 1},
        "logging": {"retention": {"mcp_log_max_mb": 1, "mcp_log_backups": 2}},
    }
    home, app = _prepare_overlay(om, tmp_path, monkeypatch, cfg)
    mcp_log = home / ".engram" / "mcp-http.log"
    mcp_log.write_bytes(b"M" * 3_000_000)
    seen = {}

    def fake_popen(cmd, env=None, cwd=None, stdout=None, stderr=None, creationflags=0):
        seen["env"] = env
        seen["fh"] = stdout
        seen["size_at_spawn"] = os.path.getsize(mcp_log)
        seen["rotated_at_spawn"] = (home / ".engram" / "mcp-http.log.1").exists()
        proc = mock.Mock()
        proc.pid = 4242
        return proc

    monkeypatch.setattr(om.subprocess, "Popen", fake_popen)
    proc = app._start_mcp_http_server()

    assert proc is not None and proc.pid == 4242
    assert seen["rotated_at_spawn"] is True  # 자식을 띄우기 전에 회전됨
    assert seen["size_at_spawn"] == 0
    assert (home / ".engram" / "mcp-http.log.1").read_bytes() == b"M" * 3_000_000  # 기존 파일 보존
    assert seen["env"]["ENGRAM_MCP_LOG_PATH"] == str(mcp_log)
    assert seen["env"]["ENGRAM_MCP_LOG_MAX_BYTES"] == str(1024 * 1024)
    assert seen["env"]["ENGRAM_MCP_LOG_BACKUPS"] == "2"
    assert seen["fh"].closed is True  # overlay 쪽 핸들 닫힘


def test_overlay_start_mcp_closes_handle_when_spawn_fails(tmp_path, monkeypatch):
    from overlay import main as om

    cfg = {"mcp": {"http_port": 17999}, "overlay": {"stm_server_port": 1}}
    home, app = _prepare_overlay(om, tmp_path, monkeypatch, cfg)
    handles = []

    def boom(cmd, **kw):
        handles.append(kw["stdout"])
        raise OSError("spawn failed")

    monkeypatch.setattr(om.subprocess, "Popen", boom)
    assert app._start_mcp_http_server() is None
    assert handles and handles[0].closed is True

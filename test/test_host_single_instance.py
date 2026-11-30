"""Host single-instance mutex and stale _MEI cleanup (core/entrypoint.py, core/install/mei_cleanup.py)."""
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows named mutex / exclusive file open")


def _name():
    return "Local" + chr(92) + "AMBER-ENGRAM-test-" + uuid.uuid4().hex


def test_second_acquire_of_the_same_mutex_is_refused():
    from core import entrypoint

    name = _name()
    held = entrypoint._host_mutex_handle
    try:
        assert entrypoint._acquire_host_single_instance(name, wait_seconds=0) is True
        first = entrypoint._host_mutex_handle
        assert first
        assert entrypoint._acquire_host_single_instance(name, wait_seconds=0) is False
        assert entrypoint._host_mutex_handle == first, "a refused launch must not replace the held handle"
    finally:
        entrypoint._host_mutex_handle = held


def test_force_keeps_running_for_dev_restart_handover():
    from core import entrypoint

    name = _name()
    held = entrypoint._host_mutex_handle
    try:
        assert entrypoint._acquire_host_single_instance(name, wait_seconds=0) is True
        assert entrypoint._acquire_host_single_instance(name, wait_seconds=0, force=True) is True
    finally:
        entrypoint._host_mutex_handle = held


def test_default_mutex_name_is_the_documented_one():
    from core import entrypoint

    assert entrypoint.HOST_MUTEX_NAME == "Local" + chr(92) + "AMBER-ENGRAM-host"


def _launch_run(env_extra):
    """Run core.entrypoint.run() in a child, with the overlay import stubbed out."""
    code = (
        "import sys, types\n"
        "sys.path.insert(0, r'%s')\n"
        "import core.entrypoint as e\n"
        "e._dispatch_backend_role = lambda: False\n"
        "e._raw_log = lambda m: print('LOG', m)\n"
        "e._shutdown_existing_overlay = lambda: True  # never touch a real running overlay\n"
        "stub = types.ModuleType('overlay.main'); stub.main = lambda: print('MAIN-RAN')\n"
        "pkg = types.ModuleType('overlay'); pkg.__path__ = []\n"
        "sys.modules['overlay'] = pkg; sys.modules['overlay.main'] = stub\n"
        "e.run()\n" % ROOT
    )
    # Isolated profile: logs and ~/.engram state go to a throw-away folder, not the real one.
    home = tempfile.mkdtemp(prefix="engram-host-mutex-")
    env = dict(os.environ, PYTHONIOENCODING="utf-8", USERPROFILE=home, HOME=home, TEMP=home, TMP=home, **env_extra)
    return subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", env=env,
    )


def _test_mutex_name() -> str:
    # 이 PC 에서 실제 호스트가 진짜 이름의 mutex 를 쥐고 있으므로 테스트마다 다른 이름을 쓴다.
    return "Local\\AMBER-ENGRAM-host-test-%d-%d" % (os.getpid(), time.monotonic_ns())


def test_second_host_process_exits_zero_without_starting_the_overlay():
    name = _test_mutex_name()
    # A first process holds the host mutex; the second must log and exit 0.
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import ctypes,time;k=ctypes.WinDLL('kernel32');k.CreateMutexW.restype=ctypes.c_void_p;"
         "h=k.CreateMutexW(None,False,%r);print('HELD',flush=True);time.sleep(60)" % name],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "HELD"
        second = _launch_run({"ENGRAM_HOST_MUTEX_WAIT_SEC": "0", "ENGRAM_DEV_SOURCE_RESTART": "",
                              "ENGRAM_HOST_MUTEX_NAME": name})
        output, _ = second.communicate(timeout=60)
        assert second.returncode == 0, output
        assert "MAIN-RAN" not in output
        assert "mutex" in output
    finally:
        holder.kill()
        holder.wait(timeout=10)


def test_restart_handoff_waits_for_the_old_host_to_release_the_mutex():
    name = _test_mutex_name()
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import ctypes,time;k=ctypes.WinDLL('kernel32');k.CreateMutexW.restype=ctypes.c_void_p;"
         "h=k.CreateMutexW(None,False,%r);print('HELD',flush=True);time.sleep(2)" % name],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "HELD"
        started = time.monotonic()
        second = _launch_run({"ENGRAM_HOST_MUTEX_WAIT_SEC": "20", "ENGRAM_DEV_SOURCE_RESTART": "",
                              "ENGRAM_HOST_MUTEX_NAME": name})
        output, _ = second.communicate(timeout=60)
        assert "MAIN-RAN" in output, output  # old host exited -> the new one took over
        assert time.monotonic() - started < 20
    finally:
        holder.kill()
        holder.wait(timeout=10)


def _mei(temp, name, dist_info=True, dll=True):
    folder = temp / name
    folder.mkdir(parents=True)
    if dist_info:
        (folder / "mcp-1.0.0.dist-info").mkdir()
    if dll:
        (folder / "python313.dll").write_bytes(b"dll")
    return folder


def test_cleanup_stale_mei_applies_the_four_conditions():
    from core.install import mei_cleanup

    with tempfile.TemporaryDirectory() as tmp:
        temp = Path(tmp)
        free = _mei(temp, "_MEI111")
        held = _mei(temp, "_MEI222")
        no_dist_info = _mei(temp, "_MEI333", dist_info=False)
        young = _mei(temp, "_MEI444")
        wrong_name = _mei(temp, "_MEIxyz")
        other_app = _mei(temp, "something_else")
        future = time.time() + 7200  # pretend two hours have passed

        with open(held / "python313.dll", "rb"):
            removed = mei_cleanup.cleanup_stale_mei(temp, now=future)
        assert removed == [str(free)] or set(removed) == {str(free), str(young)}
        assert held.exists(), "python dll in use -> keep"
        for kept in (no_dist_info, wrong_name, other_app):
            assert kept.exists()

        # Younger than an hour: nothing qualifies (now == actual time).
        fresh = _mei(temp, "_MEI555")
        assert mei_cleanup.cleanup_stale_mei(temp) == []
        assert fresh.exists()


def test_cleanup_stale_mei_probes_versioned_dll_not_the_forwarder():
    from core.install import mei_cleanup

    with tempfile.TemporaryDirectory() as tmp:
        temp = Path(tmp)
        locked = _mei(temp, "_MEI901", dll=False)
        (locked / "python3.dll").write_bytes(b"fwd")
        (locked / "python311.dll").write_bytes(b"dll")
        forwarder_only = _mei(temp, "_MEI902", dll=False)
        (forwarder_only / "python3.dll").write_bytes(b"fwd")
        pyd_held = _mei(temp, "_MEI903")
        (pyd_held / "_ssl.pyd").write_bytes(b"pyd")
        free = _mei(temp, "_MEI904", dll=False)
        (free / "python3.dll").write_bytes(b"fwd")
        (free / "python311.dll").write_bytes(b"dll")

        with open(locked / "python311.dll", "rb"), open(pyd_held / "_ssl.pyd", "rb"):
            removed = mei_cleanup.cleanup_stale_mei(temp, now=time.time() + 7200)
        assert removed == [str(free)]
        assert locked.exists(), "only python311.dll locked -> keep"
        assert forwarder_only.exists(), "no versioned dll -> in use"
        assert pyd_held.exists(), "locked _ssl.pyd -> keep"


def test_default_host_mutex_wait_is_sixty_seconds(monkeypatch):
    from core import entrypoint

    seen = {}
    monkeypatch.delenv("ENGRAM_HOST_MUTEX_WAIT_SEC", raising=False)

    class _Clock:
        t = 0.0

    monkeypatch.setattr(entrypoint.time, "monotonic", lambda: _Clock.t)
    monkeypatch.setattr(entrypoint.time, "sleep", lambda s: setattr(_Clock, "t", _Clock.t + max(s, 1.0)))
    monkeypatch.setattr(entrypoint, "_raw_log", lambda m: seen.setdefault("logs", []).append(m))
    name = _name()
    held = entrypoint._host_mutex_handle
    try:
        assert entrypoint._acquire_host_single_instance(name, wait_seconds=0) is True
        assert entrypoint._acquire_host_single_instance(name) is False
        assert 59 <= _Clock.t <= 62, _Clock.t
        logs = seen["logs"]
        assert sum("waiting up to 60s" in m for m in logs) == 1
        assert sum("exiting" in m for m in logs) == 1
    finally:
        entrypoint._host_mutex_handle = held


def test_cleanup_stale_mei_never_raises_for_a_missing_temp_dir():
    from core.install import mei_cleanup

    assert mei_cleanup.cleanup_stale_mei(Path(tempfile.gettempdir()) / ("nope-" + uuid.uuid4().hex)) == []

r"""Remove stale PyInstaller onefile extraction folders left by the old onefile bridge.

Killed client sessions never run the onefile bootloader's cleanup, so each one leaves
~50 MB in %TEMP%\_MEIxxxx. The onedir bridge unpacks nothing, but the leftovers of
earlier versions remain until something deletes them. Same rule as
installer/sidestep-engram-bridge.ps1 (CleanupTemp): a folder qualifies only when it is
``_MEI<digits>``, holds an ``mcp-*.dist-info`` directory, is older than an hour and its
versioned interpreter DLL (``python3NN.dll``, not the python3.dll forwarder; plus
_ctypes.pyd/_ssl.pyd when present) can be opened with no sharing (proof that no process
uses it). A folder without a versioned DLL is treated as in use.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import time
from pathlib import Path

MIN_AGE_SECONDS = 3600
_NAME = re.compile(r"^_MEI\d+$")
_VERSIONED_DLL = re.compile(r"^python3\d+\.dll$", re.IGNORECASE)
_EXTRA_PROBES = ("_ctypes.pyd", "_ssl.pyd")


def _opens_exclusively(path: Path) -> bool:
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    generic_read, open_existing = 0x80000000, 3
    handle = kernel32.CreateFileW(str(path), generic_read, 0, None, open_existing, 0x80, None)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        return False
    kernel32.CloseHandle(handle)
    return True


def _folder_in_use(folder: Path) -> bool:
    """True when the folder may be used by a running process (or we cannot tell).

    The versioned interpreter DLL (python311.dll) is what a running onefile bridge keeps
    loaded; python3.dll (the stable-ABI forwarder) usually is not. No versioned DLL means
    unknown -> in use. Extension modules that are normally loaded are probed as well.
    """
    versioned = sorted(p for p in folder.iterdir() if p.is_file() and _VERSIONED_DLL.match(p.name))
    if not versioned:
        return True
    probes = list(versioned)
    probes.extend(folder / n for n in _EXTRA_PROBES if (folder / n).is_file())
    return not all(_opens_exclusively(p) for p in probes)


def cleanup_stale_mei(
    temp_dir: str | os.PathLike[str] | None = None,
    min_age_seconds: float = MIN_AGE_SECONDS,
    now: float | None = None,
) -> list[str]:
    """Delete qualifying folders; return the removed paths. Never raises."""
    removed: list[str] = []
    try:
        root = Path(temp_dir) if temp_dir else Path(tempfile.gettempdir())
        current = time.time() if now is None else now
        entries = [p for p in root.iterdir() if _NAME.match(p.name) and p.is_dir()]
    except OSError:
        return removed
    for folder in entries:
        try:
            if not any(folder.glob("mcp-*.dist-info")):
                continue
            stat = folder.stat()
            newest = max(stat.st_mtime, stat.st_ctime)
            if current - newest < min_age_seconds:
                continue
            if _folder_in_use(folder):
                continue
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                removed.append(str(folder))
        except OSError:
            continue
    return removed


def start_background_cleanup() -> None:
    """Run the cleanup on a daemon thread (non-blocking, failure-tolerant)."""
    import threading

    def _run() -> None:
        try:
            cleanup_stale_mei()
        except Exception:
            pass

    threading.Thread(target=_run, name="mei-cleanup", daemon=True).start()

"""Discovery file and helpers shared by the semantic worker and its supervisor.

The worker listens on 127.0.0.1 on an ephemeral port and requires a Bearer token
(same model as overlay/state_api.py). Port, pid and token are published in a
user-only file so a restarted MCP front can find and adopt a worker that is still
healthy. The token travels only through the environment and this file - never
argv, never logs.
"""

from __future__ import annotations

import getpass
import json
import os
import secrets
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = 1
TOKEN_ENV = "ENGRAM_SEMANTIC_WORKER_TOKEN"
DISCOVERY_FILENAME = "semantic-worker-v1.json"


def discovery_path(db_root: str | os.PathLike[str] | None = None) -> Path:
    if db_root is None:
        from core.config.runtime_config import get_db_root_dir

        db_root = get_db_root_dir()
    return Path(db_root) / "temp" / DISCOVERY_FILENAME


def new_credentials() -> tuple[str, str]:
    """(instance_id, token)"""
    return uuid.uuid4().hex, secrets.token_urlsafe(32)


def authorized(header: str | None, token: str) -> bool:
    return bool(header and token and header.startswith("Bearer ") and secrets.compare_digest(header[7:], token))


def pid_alive(pid: int) -> bool:
    """Whether a process with this pid is running. Never signals the process."""
    if not pid or pid < 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            # Access denied still means the process exists; invalid parameter means it does not.
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _protect_current_user(path: Path) -> None:
    if os.name == "nt":
        domain = os.environ.get("USERDOMAIN", "").strip()
        user = getpass.getuser()
        account = domain + chr(92) + user if domain else user
        result = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{account}:F"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            raise OSError("unable to protect the semantic worker discovery file")
    elif stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise OSError("semantic worker discovery file permissions are not private")


def publish_discovery(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write the discovery file, readable by the current user only."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".semantic-worker-", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        os.chmod(temp_path, 0o600)
        _protect_current_user(temp_path)
        body = {"schema_version": PROTOCOL_VERSION, "host": "127.0.0.1", **payload}
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = -1
            json.dump(body, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        if fd >= 0:
            os.close(fd)
        if temp_path.exists():
            temp_path.unlink()


def read_discovery(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != PROTOCOL_VERSION:
        return None
    if not isinstance(data.get("port"), int) or not isinstance(data.get("token"), str):
        return None
    return data


def remove_discovery_if_owner(path: Path, instance_id: str) -> None:
    try:
        if json.loads(path.read_text(encoding="utf-8")).get("instance_id") == instance_id:
            path.unlink()
    except (OSError, ValueError):
        pass

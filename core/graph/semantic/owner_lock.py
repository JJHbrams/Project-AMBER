"""Single-writer guard for the Kuzu semantic graph (GitHub issue #18).

Kuzu allows exactly one process to open a database for writing, and an embedded
database opened from several processes at once corrupts or blocks. The semantic
worker is the only process that may open it; this lock makes that a property of
the OS instead of a convention. It is acquired *before* ``kuzu.Database`` and is
held until the process exits (the OS releases it even on a crash).

The lock lives next to the database directory: ``<db_root>/semantic_graph.owner.lock``.
Re-acquiring it inside the process that already holds it succeeds, so a test or
a recreated ``SemanticGraph`` in the owning process is not refused.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any

LOCK_FILENAME = "semantic_graph.owner.lock"
OWNER_ENV = "ENGRAM_SEMANTIC_OWNER"


class SemanticOwnerError(RuntimeError):
    """The semantic graph may not be opened by this process."""


_held: dict[str, Any] = {}
_held_lock = threading.Lock()


def owner_lock_path(db_path: str | os.PathLike[str]) -> Path:
    return Path(db_path).resolve().parent / LOCK_FILENAME


def is_semantic_owner() -> bool:
    """True when this process declared itself the semantic graph owner."""
    return os.environ.get(OWNER_ENV, "") == "1"


def require_semantic_owner() -> None:
    if not is_semantic_owner():
        raise SemanticOwnerError(
            "this process is not the semantic graph owner "
            f"({OWNER_ENV}=1 is only set by the semantic worker)"
        )


def _try_lock(handle: Any) -> bool:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def acquire_owner_lock(db_path: str | os.PathLike[str]) -> Path:
    """Take the exclusive owner lock for ``db_path`` or raise SemanticOwnerError."""
    path = owner_lock_path(db_path)
    key = os.path.normcase(str(path))
    with _held_lock:
        if key in _held:
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+b")
        if not _try_lock(handle):
            handle.close()
            raise SemanticOwnerError(f"semantic graph is owned by another process ({path.name} is locked)")
        try:
            # Informational only; the lock itself is the byte at offset 0.
            handle.seek(16)
            handle.truncate(16)
            handle.write(f"pid={os.getpid()}\n".encode("ascii"))
            handle.flush()
        except OSError:
            pass
        _held[key] = handle
        return path


def release_owner_lock(db_path: str | os.PathLike[str]) -> None:
    """Release the lock held by this process (tests and orderly shutdown)."""
    key = os.path.normcase(str(owner_lock_path(db_path)))
    with _held_lock:
        handle = _held.pop(key, None)
    if handle is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()

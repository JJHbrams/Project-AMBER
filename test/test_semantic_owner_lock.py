"""Issue #18 step 1: exactly one process may open the Kuzu graph."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

_HOLDER = (
    "import sys\n"
    "from core.graph.semantic.owner_lock import acquire_owner_lock\n"
    "acquire_owner_lock(sys.argv[1])\n"
    "print('locked', flush=True)\n"
    "sys.stdin.read()\n"
)


def _spawn_holder(db_path: Path) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")])}
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(db_path)],
        cwd=str(ROOT), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    assert proc.stdout.readline().strip() == "locked"
    return proc


def _stop(proc: subprocess.Popen) -> None:
    proc.stdin.close()
    proc.wait(timeout=20)


def test_second_process_cannot_take_the_owner_lock(tmp_path):
    from core.graph.semantic.owner_lock import SemanticOwnerError, acquire_owner_lock, release_owner_lock

    db_path = tmp_path / "semantic_graph"
    holder = _spawn_holder(db_path)
    try:
        with pytest.raises(SemanticOwnerError):
            acquire_owner_lock(db_path)
    finally:
        _stop(holder)
    # the OS drops the lock with the holder; a successor can now own it
    acquire_owner_lock(db_path)
    release_owner_lock(db_path)


def test_semantic_graph_refuses_to_open_while_another_process_owns_it(tmp_path):
    from core.graph.semantic.semantic_graph import SemanticGraph

    db_path = tmp_path / "semantic_graph"
    holder = _spawn_holder(db_path)
    try:
        graph = SemanticGraph(db_path=str(db_path))
        assert graph.enabled is False
        status = graph.semantic_status()
        assert status["state"] == "failed"
        assert "owned by another process" in status["reason"]
        assert not db_path.exists(), "Kuzu must not have touched the database files"
    finally:
        _stop(holder)


def test_owner_lock_is_reentrant_inside_the_owning_process(tmp_path):
    from core.graph.semantic.owner_lock import acquire_owner_lock, release_owner_lock

    db_path = tmp_path / "semantic_graph"
    acquire_owner_lock(db_path)
    acquire_owner_lock(db_path)
    release_owner_lock(db_path)


def test_get_semantic_graph_requires_the_owner_env(monkeypatch):
    from core.graph.semantic import semantic_graph
    from core.graph.semantic.owner_lock import OWNER_ENV, SemanticOwnerError

    monkeypatch.delenv(OWNER_ENV, raising=False)
    monkeypatch.setattr(semantic_graph, "_sg_instance", None)
    with pytest.raises(SemanticOwnerError):
        semantic_graph.get_semantic_graph()
    assert semantic_graph._sg_instance is None

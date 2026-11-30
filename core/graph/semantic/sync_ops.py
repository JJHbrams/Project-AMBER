"""Semantic sync operations as plain functions (GitHub issue #18).

These used to live in mcp_server.py and reached the graph through the process
singleton. They now take the graph as an argument so that exactly one process --
the semantic worker -- runs them against Kuzu, and the memories checkpoint file
has a single writer. Nothing here imports mcp_server.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone

from core.config.runtime_config import get_cfg_value, get_db_root_dir
from core.storage.db import get_connection

logger = logging.getLogger(__name__)

MEMORIES_SYNC_STATE_FILENAME = "memories_sync_state.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.{uuid.uuid4().hex}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                logger.warning("temp sync checkpoint delete failed: %s", tmp_path, exc_info=True)


# -- memories checkpoint (only the worker writes it) ---------------------------


def memories_sync_state_path() -> str:
    return os.path.join(get_db_root_dir(), "temp", MEMORIES_SYNC_STATE_FILENAME)


def load_memories_sync_checkpoint() -> int:
    path = memories_sync_state_path()
    try:
        with open(path, encoding="utf-8") as f:
            payload = json.load(f)
        return max(0, int(payload.get("last_memory_id", 0)))
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        logger.warning("memories sync checkpoint read failed: %s", path, exc_info=True)
        return 0


def save_memories_sync_checkpoint(last_memory_id: int) -> None:
    _atomic_write_json(
        memories_sync_state_path(),
        {"last_memory_id": max(0, int(last_memory_id)), "updated_at": _now_iso()},
    )


# -- drift scan / incremental sync ----------------------------------------------


async def scan_memory_drift(sg) -> dict:
    conn = get_connection()
    try:
        canonical_ids = [int(row[0]) for row in conn.execute("SELECT id FROM memories ORDER BY id").fetchall()]
    finally:
        conn.close()

    sqlite_max = max(canonical_ids, default=0)
    saved_checkpoint = load_memories_sync_checkpoint()
    reconciliation = await sg.reconcile_episodes([str(memory_id) for memory_id in canonical_ids], apply=False)
    embedding_staleness = await sg.embedding_staleness()
    missing_ids = sorted(int(memory_id) for memory_id in reconciliation.get("missing_ids", []))
    if int(embedding_staleness.get("episodes", 0)) > 0:
        effective_checkpoint = 0
    elif missing_ids:
        effective_checkpoint = max(0, min(missing_ids) - 1)
    else:
        effective_checkpoint = sqlite_max
    effective_checkpoint = min(effective_checkpoint, sqlite_max)
    save_memories_sync_checkpoint(effective_checkpoint)
    return {
        "checkpoint_id": effective_checkpoint,
        "saved_checkpoint_id": saved_checkpoint,
        "sqlite_max_memory_id": sqlite_max,
        "kuzu_episode_count": int(reconciliation.get("episode_count_before", 0)),
        "drift": {
            "missing_ids": [str(memory_id) for memory_id in reconciliation.get("missing_ids", [])],
            "stale_ids": [str(memory_id) for memory_id in reconciliation.get("stale_ids", [])],
            "unlinked_episode_ids": [
                str(memory_id) for memory_id in reconciliation.get("unlinked_episode_ids", [])
            ],
            "embedding_model": embedding_staleness.get("model", ""),
            "stale_embedding_kg_nodes": int(embedding_staleness.get("kg_nodes", 0)),
            "stale_embedding_episodes": int(embedding_staleness.get("episodes", 0)),
        },
    }


async def sync_memories_incremental(
    sg,
    cancel_event: threading.Event | None = None,
    scan_result: dict | None = None,
) -> dict:
    batch_size = max(50, int(get_cfg_value("sync.memories_batch_size", 300)))
    scan = scan_result or await scan_memory_drift(sg)
    checkpoint_id = int(scan["checkpoint_id"])
    last_synced_id = checkpoint_id
    processed = 0

    conn = get_connection()
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                save_memories_sync_checkpoint(last_synced_id)
                return {**scan, "status": "cancelled", "processed": processed, "checkpoint_id": last_synced_id}

            rows = conn.execute(
                "SELECT id, session_id, content, keywords, created_at FROM memories WHERE id > ? ORDER BY id LIMIT ?",
                (last_synced_id, batch_size),
            ).fetchall()
            if not rows:
                break

            for row in rows:
                if cancel_event is not None and cancel_event.is_set():
                    save_memories_sync_checkpoint(last_synced_id)
                    return {**scan, "status": "cancelled", "processed": processed, "checkpoint_id": last_synced_id}
                row_id = int(row[0] or 0)
                upserted = await sg.upsert_episode(
                    episode_id=str(row_id),
                    content=row[2] or "",
                    keywords=row[3] or "",
                    session_id=str(row[1] or ""),
                    created_at=row[4] or "",
                )
                if not upserted:
                    save_memories_sync_checkpoint(last_synced_id)
                    return {
                        **scan,
                        "status": "failed",
                        "processed": processed,
                        "checkpoint_id": last_synced_id,
                        "failed_memory_id": row_id,
                        "error": f"upsert_episode returned False for memory {row_id}",
                    }
                if row_id > last_synced_id:
                    last_synced_id = row_id
                processed += 1

            if last_synced_id > checkpoint_id:
                save_memories_sync_checkpoint(last_synced_id)
                checkpoint_id = last_synced_id

            if len(rows) < batch_size:
                break
    finally:
        conn.close()

    return {**scan, "status": "success", "processed": processed, "checkpoint_id": last_synced_id}


async def memories_sync_full(sg, threshold: float | None = None, top_k: int = 3) -> dict:
    """Upsert every SQLite memory as an EpisodeNode and link it to KGNodes semantically."""
    if not sg.enabled:
        return {"error": "SemanticGraph disabled - Kuzu is not available"}

    db_conn = get_connection()
    try:
        rows = db_conn.execute(
            "SELECT id, session_id, content, keywords, created_at FROM memories ORDER BY id"
        ).fetchall()
    finally:
        db_conn.close()

    total = len(rows)
    success = 0
    failed = 0
    for row in rows:
        ok = await sg.upsert_episode(
            episode_id=str(row[0]),
            content=row[2] or "",
            keywords=row[3] or "",
            session_id=str(row[1] or ""),
            created_at=row[4] or "",
        )
        if ok:
            success += 1
        else:
            failed += 1

    effective_threshold = (
        float(threshold)
        if threshold is not None
        else float(get_cfg_value("memory.ep_to_kg.semantic_threshold", 0.55))
    )
    link_result = await sg.sync_all_ep_to_kg(sem_threshold=effective_threshold, top_k=top_k)
    return {
        "status": "ok",
        "total": total,
        "success": success,
        "failed": failed,
        "threshold": effective_threshold,
        "ep_to_kg": link_result,
    }


async def manual_memories_sync(sg, threshold: float | None = None, top_k: int = 3) -> dict:
    """Body of the memories_sync tool: full upsert plus a drift scan for the status file."""
    result = await memories_sync_full(sg, threshold=threshold, top_k=top_k)
    if result.get("status") != "ok" or int(result.get("failed", 0) or 0) > 0:
        raise RuntimeError(f"manual memories sync failed: {result}")
    scan = await scan_memory_drift(sg)
    return {**result, "sync_status": scan}


async def reconcile_memories(sg, apply: bool = False) -> dict:
    if not sg.enabled:
        raise RuntimeError("SemanticGraph disabled - Kuzu is not available")

    def _load_canonical_ids() -> list[str]:
        db_conn = get_connection()
        try:
            return [str(row[0]) for row in db_conn.execute("SELECT id FROM memories").fetchall()]
        finally:
            db_conn.close()

    return await sg.reconcile_episodes(_load_canonical_ids, apply=apply)


# -- post-session stages (worker ops) -------------------------------------------


async def episode_sync_stage(sg, cancel_event: threading.Event | None, scan_result: dict | None) -> dict:
    """Incremental episode sync followed by a re-scan. A non-success result is returned as is."""
    result = await sync_memories_incremental(sg, cancel_event, scan_result)
    if result.get("status") != "success":
        return result
    post_scan = await scan_memory_drift(sg)
    return {**result, "checkpoint_id": post_scan["checkpoint_id"], "post_sync_scan": post_scan}

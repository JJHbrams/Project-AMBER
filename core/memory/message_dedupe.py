"""messages / archive.turns 의 중복 행을 계획하고 정리한다(일회성 정비용).

배경: 1.5.28 이전 행은 source_uuid 가 NULL 이라 overlay 재시작 때 transcript 를 다시
읽으면 같은 발화가 한 번 더 들어갔다. 여기서는 두 종류를 구분한다.

  D1 (적용 대상)  같은 세션 안에서 (role, content, source_cwd) 가 같은 source_uuid NULL 행.
                 가장 작은 id 만 남긴다. 뒤 사본이 uuid 를 갖고 있으면 그 사본을 먼저 지우고
                 uuid 를 남긴 행으로 옮긴다(부분 UNIQUE 인덱스를 어기지 않는 순서).
  D2 (보고 전용)  세션을 가로지른 재적재 = 더 앞선 세션에 이미 있는 (role, content) 가
                 3개 이상 연속으로 나오는 구간. apply_d2 를 명시해야만 지운다.

메시지 id 를 가리키는 곳은 session_checkpoints.last_message_id 와
session_checkpoint_claims.last_message_id 뿐이다. 지운 행을 가리키면 stm_promoter 의
watermark row missing 분기가 돌므로 같은 세션의 살아남은 최대 id(원래 값 이하)로 옮긴다.
persona_examples.source_turn_id 는 archive.turns.id 를 가리키는 soft pointer 라서
아카이브에서 지운 행을 가리키면 남긴 행으로 옮긴다.

engram.db 와 archive.db 는 서로 다른 트랜잭션이고(engram 먼저), 세션 단위로 묶어 쓴다.
보고서에는 개수만 들어간다. 본문은 어디에도 남기지 않는다.
"""

from __future__ import annotations

import bisect
import hashlib
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from core.memory.transcript_recovery import open_db

D2_MIN_RUN = 3
_CHUNK = 400
_SEP = bytes([0])


def _empty(value) -> bool:
    return value is None or value == ""


def _digest(role: str, content: str) -> bytes:
    h = hashlib.blake2b(digest_size=8)
    h.update(role.encode("utf-8", errors="replace"))
    h.update(_SEP)
    h.update(content.encode("utf-8", errors="replace"))
    return h.digest()


def _chunks(items: List[int], size: int = _CHUNK) -> Iterator[List[int]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


# -- 순수 계획 로직 --------------------------------------------------------------


def plan_d1_messages(rows: List[tuple]) -> Tuple[List[int], List[Tuple[int, int, str]]]:
    """rows: (id, role, content, source_cwd, source_uuid) id 오름차순.

    반환: (지울 id 들 - uuid 이전용 사본 제외, [(남길 id, 지울 사본 id, uuid)]).
    """
    groups: Dict[tuple, List[tuple]] = {}
    for r in rows:
        groups.setdefault((r[1], r[2], r[3] or ""), []).append(r)
    delete: List[int] = []
    moves: List[Tuple[int, int, str]] = []
    for grp in groups.values():
        nulls = [r for r in grp if _empty(r[4])]
        if not nulls:
            continue
        kept = nulls[0]
        delete.extend(r[0] for r in nulls[1:])
        later = [r for r in grp if not _empty(r[4]) and r[0] > kept[0]]
        if later:
            moves.append((kept[0], later[0][0], later[0][4]))
    return delete, moves


def plan_d1_turns(rows: List[tuple], *, with_ts: bool = True) -> List[Tuple[int, int]]:
    """rows: (id, role, content, ts, source_uuid) id 오름차순. 반환: [(지울 id, 남길 id)]."""
    kept: Dict[tuple, int] = {}
    out: List[Tuple[int, int]] = []
    for r in rows:
        if not _empty(r[4]):
            continue
        key = (r[1], r[2], (r[3] or "") if with_ts else "")
        if key in kept:
            out.append((r[0], kept[key]))
        else:
            kept[key] = r[0]
    return out


class D2Detector:
    """세션을 id 순서로 먹여 가며 앞선 세션에 이미 있던 3연속 구간의 행 id 를 모은다."""

    def __init__(self, min_run: int = D2_MIN_RUN) -> None:
        self.min_run = min_run
        self.seen: Dict[tuple, int] = {}

    def feed(self, session_id: int, items: List[Tuple[int, str, str, bool]]) -> List[int]:
        """items: (id, role, content, deletable). 반환: 이 세션의 D2 후보 중 지울 수 있는 id."""
        n, k = len(items), self.min_run
        if n < k:
            return []
        digests = [_digest(it[1], it[2]) for it in items]
        marked = [False] * n
        windows = [tuple(digests[i:i + k]) for i in range(n - k + 1)]
        for i, w in enumerate(windows):
            first = self.seen.get(w)
            if first is not None and first != session_id:
                for j in range(i, i + k):
                    marked[j] = True
        for w in windows:
            self.seen.setdefault(w, session_id)
        return [items[i][0] for i in range(n) if marked[i] and items[i][3]]


def _remap_target(survivors: List[int], old: int) -> int:
    """survivors(오름차순) 중 old 이하 최대값, 없으면 0."""
    pos = bisect.bisect_right(survivors, old)
    return survivors[pos - 1] if pos else 0


# -- engram.db -----------------------------------------------------------------


def _checkpoint_map(conn: sqlite3.Connection) -> Dict[int, int]:
    return {int(r[0]): int(r[1]) for r in conn.execute(
        "SELECT session_id, last_message_id FROM session_checkpoints")}


def _count_missing_watermarks(conn: sqlite3.Connection) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) FROM session_checkpoints c WHERE c.last_message_id > 0 AND NOT EXISTS "
        "(SELECT 1 FROM messages m WHERE m.id = c.last_message_id AND m.session_id = c.session_id)"
    ).fetchone()[0])


def plan_engram(db_dir: Path, *, with_d2: bool = True) -> Dict[str, Any]:
    conn = open_db(db_dir, readonly=True)
    try:
        watermarks = _checkpoint_map(conn)
        total = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
        null_uuid = int(conn.execute(
            "SELECT COUNT(*) FROM messages WHERE source_uuid IS NULL OR source_uuid=''").fetchone()[0])
        session_ids = [int(r[0]) for r in conn.execute(
            "SELECT DISTINCT session_id FROM messages ORDER BY session_id")]
        det = D2Detector()
        per: Dict[int, Dict[str, Any]] = {}
        d1_rows = d1_moves = d2_rows = 0
        wm_d1 = wm_d2 = 0
        d1_sessions = d2_sessions = 0
        for sid in session_ids:
            rows = [tuple(r) for r in conn.execute(
                "SELECT id, role, content, source_cwd, source_uuid FROM messages "
                "WHERE session_id=? ORDER BY id", (sid,))]
            delete, moves = plan_d1_messages(rows)
            gone = set(delete) | {m[1] for m in moves}
            d2: List[int] = []
            if with_d2:
                items = [(r[0], r[1], r[2], _empty(r[4])) for r in rows if r[0] not in gone]
                d2 = det.feed(sid, items)
            if not (delete or moves or d2):
                continue
            per[sid] = {"d1": delete, "moves": moves, "d2": d2}
            if delete or moves:
                d1_sessions += 1
                d1_rows += len(gone)
                d1_moves += len(moves)
                if watermarks.get(sid, 0) in gone:
                    wm_d1 += 1
            if d2:
                d2_sessions += 1
                d2_rows += len(d2)
                if watermarks.get(sid, 0) in set(d2):
                    wm_d2 += 1
        missing_wm = _count_missing_watermarks(conn)
    finally:
        conn.close()
    return {
        "per_session": per,
        "counts": {
            "messages_total": total,
            "messages_null_uuid": null_uuid,
            "d1_rows": d1_rows,
            "d1_uuid_moves": d1_moves,
            "d1_sessions": d1_sessions,
            "d1_watermarks_to_remap": wm_d1,
            "d2_rows": d2_rows,
            "d2_sessions": d2_sessions,
            "d2_watermarks_to_remap": wm_d2,
            "watermarks_missing_row_now": missing_wm,
        },
    }


def _remap_claims_for_deleted(conn: sqlite3.Connection, sid: int, gone: set, survivors: List[int]) -> None:
    """지운 행을 가리키는 completed 클레임만 옮기고, 그 외 지운 행 클레임은 버린다.

    transcript_recovery._remap_claims 와 같은 규칙이다(completed 는 새 id 로, failed 는 폐기).
    영향 없는 클레임은 건드리지 않는다.
    """
    rows = conn.execute(
        "SELECT last_message_id, status, claim_id, claimed_at FROM session_checkpoint_claims "
        "WHERE session_id=?", (sid,)).fetchall()
    for r in rows:
        old = int(r[0])
        if old not in gone:
            continue
        conn.execute("DELETE FROM session_checkpoint_claims WHERE session_id=? AND last_message_id=?",
                     (sid, old))
        if r[1] != "completed":
            continue
        new = _remap_target(survivors, old)
        if new:
            conn.execute(
                "INSERT OR IGNORE INTO session_checkpoint_claims"
                "(session_id,last_message_id,claim_id,status,claimed_at) VALUES(?,?,?,?,?)",
                (sid, new, r[2], "completed", r[3]))


def _apply_engram_session(conn: sqlite3.Connection, sid: int, delete_ids: List[int],
                          moves: List[Tuple[int, int, str]]) -> Dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        # A 'processing' claim older than the checkpoint lease is abandoned — the checkpoint
        # itself treats it as expired (stm_promoter._CHECKPOINT_LEASE_SECONDS). The real DB
        # held 10 such claims 70-89 days old that would otherwise block those sessions forever.
        from core.graph.semantic.stm_promoter import _CHECKPOINT_LEASE_SECONDS
        busy = conn.execute(
            "SELECT 1 FROM session_checkpoint_claims WHERE session_id=? AND status='processing' "
            "AND claimed_at >= ?",
            (sid, time.time() - _CHECKPOINT_LEASE_SECONDS)).fetchone()
        if busy:
            conn.execute("ROLLBACK")
            return {"session_id": sid, "applied": False, "reason": "processing_claim"}
        all_gone = sorted(set(delete_ids) | {m[1] for m in moves})
        removed = 0
        for part in _chunks(all_gone):
            marks = ",".join("?" * len(part))
            removed += conn.execute(
                f"DELETE FROM messages WHERE session_id=? AND id IN ({marks})", (sid, *part)).rowcount
        if removed != len(all_gone):
            conn.execute("ROLLBACK")
            return {"session_id": sid, "applied": False, "reason": "changed_since_plan"}
        # 사본을 먼저 지웠으므로 uuid 를 남긴 행으로 옮겨도 부분 UNIQUE 인덱스와 부딪히지 않는다.
        for kept_id, _carrier, uuid in moves:
            conn.execute(
                "UPDATE messages SET source_uuid=? WHERE id=? AND session_id=? "
                "AND (source_uuid IS NULL OR source_uuid='')", (uuid, kept_id, sid))
        survivors = [int(r[0]) for r in conn.execute(
            "SELECT id FROM messages WHERE session_id=? ORDER BY id", (sid,))]
        gone_set = set(all_gone)
        cp = conn.execute(
            "SELECT last_message_id FROM session_checkpoints WHERE session_id=?", (sid,)).fetchone()
        remapped = False
        if cp and int(cp[0]) in gone_set:
            conn.execute("UPDATE session_checkpoints SET last_message_id=? WHERE session_id=?",
                         (_remap_target(survivors, int(cp[0])), sid))
            remapped = True
        _remap_claims_for_deleted(conn, sid, gone_set, survivors)
        conn.execute("COMMIT")
        return {"session_id": sid, "applied": True, "deleted": len(all_gone),
                "watermark_remapped": remapped}
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _count_reasons(results: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in results:
        if not r.get("applied"):
            reason = r.get("reason", "unknown")
            out[reason] = out.get(reason, 0) + 1
    return out


def apply_engram(db_dir: Path, plan: Dict[str, Any], *, apply_d2: bool = False) -> Dict[str, Any]:
    conn = open_db(db_dir, readonly=False)
    results: List[Dict[str, Any]] = []
    try:
        for sid in sorted(plan["per_session"]):
            ent = plan["per_session"][sid]
            delete = list(ent["d1"]) + (list(ent["d2"]) if apply_d2 else [])
            moves = list(ent["moves"])
            if not delete and not moves:
                continue
            results.append(_apply_engram_session(conn, sid, delete, moves))
    finally:
        conn.close()
    ok = [r for r in results if r.get("applied")]
    return {
        "sessions_total": len(results),
        "sessions_applied": len(ok),
        "sessions_skipped": len(results) - len(ok),
        "rows_deleted": sum(r.get("deleted", 0) for r in ok),
        "watermarks_remapped": sum(1 for r in ok if r.get("watermark_remapped")),
        "skipped_reasons": _count_reasons(results),
    }


# -- archive.db ----------------------------------------------------------------


def _open_archive(db_dir: Path, *, readonly: bool) -> Optional[sqlite3.Connection]:
    path = Path(db_dir) / "archive.db"
    if not path.exists():
        return None
    if readonly:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30.0)
    else:
        conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _referenced_turn_ids(db_dir: Path) -> set:
    conn = open_db(db_dir, readonly=True)
    try:
        try:
            return {int(r[0]) for r in conn.execute(
                "SELECT source_turn_id FROM persona_examples WHERE source_turn_id IS NOT NULL")}
        except sqlite3.OperationalError:
            return set()
    finally:
        conn.close()


def plan_archive(db_dir: Path, *, with_d2: bool = True) -> Dict[str, Any]:
    conn = _open_archive(db_dir, readonly=True)
    if conn is None:
        return {"per_session": {}, "persona_remap": {}, "counts": {"archive_present": False}}
    referenced = _referenced_turn_ids(db_dir)
    try:
        total = int(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0])
        null_uuid = int(conn.execute(
            "SELECT COUNT(*) FROM turns WHERE source_uuid IS NULL OR source_uuid=''").fetchone()[0])
        session_ids = [r[0] for r in conn.execute(
            "SELECT DISTINCT session_id FROM turns ORDER BY session_id")]
        det = D2Detector()
        per: Dict[Any, Dict[str, Any]] = {}
        persona_remap: Dict[int, int] = {}
        d1_rows = d1_rows_no_ts = d2_rows = d1_sessions = d2_sessions = 0
        for sid in session_ids:
            if sid is None:
                cur = conn.execute(
                    "SELECT id, role, content, ts, source_uuid FROM turns WHERE session_id IS NULL ORDER BY id")
            else:
                cur = conn.execute(
                    "SELECT id, role, content, ts, source_uuid FROM turns WHERE session_id=? ORDER BY id", (sid,))
            rows = [tuple(r) for r in cur]
            pairs = plan_d1_turns(rows, with_ts=True)
            d1_rows_no_ts += len(plan_d1_turns(rows, with_ts=False))
            gone = {p[0] for p in pairs}
            d2: List[int] = []
            if with_d2 and sid is not None:
                items = [(r[0], r[1], r[2], _empty(r[4])) for r in rows if r[0] not in gone]
                d2 = det.feed(sid, items)
            if not (pairs or d2):
                continue
            per[sid] = {"d1": [p[0] for p in pairs], "d2": d2}
            for old, kept in pairs:
                if old in referenced:
                    persona_remap[old] = kept
            if pairs:
                d1_sessions += 1
                d1_rows += len(pairs)
            if d2:
                d2_sessions += 1
                d2_rows += len(d2)
    finally:
        conn.close()
    return {
        "per_session": per,
        "persona_remap": persona_remap,
        "counts": {
            "archive_present": True,
            "turns_total": total,
            "turns_null_uuid": null_uuid,
            "d1_rows": d1_rows,
            "d1_sessions": d1_sessions,
            # 참고: ts 를 키에서 빼면 재적재 사본(적재 시각이 다름)까지 잡히는 양. 적용 대상은 아니다.
            "d1_rows_if_ts_ignored": d1_rows_no_ts,
            "d2_rows": d2_rows,
            "d2_sessions": d2_sessions,
            "persona_pointers_to_remap": len(persona_remap),
        },
    }


def apply_archive(db_dir: Path, plan: Dict[str, Any], *, apply_d2: bool = False) -> Dict[str, Any]:
    conn = _open_archive(db_dir, readonly=False)
    if conn is None:
        return {"sessions_applied": 0, "rows_deleted": 0, "fts_optimized": False}
    deleted = applied = 0
    fts = False
    try:
        for sid in sorted(plan["per_session"], key=lambda s: (s is not None, s or 0)):
            ent = plan["per_session"][sid]
            ids = list(ent["d1"]) + (list(ent["d2"]) if apply_d2 else [])
            if not ids:
                continue
            conn.execute("BEGIN IMMEDIATE")
            try:
                n = 0
                for part in _chunks(ids):
                    marks = ",".join("?" * len(part))
                    n += conn.execute(f"DELETE FROM turns WHERE id IN ({marks})", part).rowcount
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            deleted += n
            applied += 1
        try:
            conn.execute("INSERT INTO turns_fts(turns_fts) VALUES('optimize')")
            fts = True
        except sqlite3.Error:
            fts = False
    finally:
        conn.close()
    return {"sessions_applied": applied, "rows_deleted": deleted, "fts_optimized": fts}


def apply_persona_remap(db_dir: Path, remap: Dict[int, int]) -> int:
    """persona_examples.source_turn_id 를 남긴 아카이브 행으로 옮긴다(세 번째 트랜잭션)."""
    if not remap:
        return 0
    conn = open_db(db_dir, readonly=False)
    changed = 0
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for old, new in remap.items():
                changed += conn.execute(
                    "UPDATE persona_examples SET source_turn_id=? WHERE source_turn_id=?",
                    (new, old)).rowcount
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()
    return changed


def vacuum(db_dir: Path) -> Dict[str, bool]:
    out: Dict[str, bool] = {}
    for name in ("engram.db", "archive.db"):
        path = Path(db_dir) / name
        if not path.exists():
            continue
        conn = sqlite3.connect(str(path), timeout=60.0, isolation_level=None)
        try:
            conn.execute("VACUUM")
            out[name] = True
        finally:
            conn.close()
    return out


# -- 검증 ----------------------------------------------------------------------


def verify(db_dir: Path) -> Dict[str, Any]:
    """D1 중복 0, 모든 watermark 가 존재하는 행을 가리킴, FTS 일치, integrity_check ok."""
    problems: List[str] = []
    checks: Dict[str, Any] = {}

    leftover = plan_engram(db_dir, with_d2=False)["counts"]
    checks["engram_d1_remaining"] = leftover["d1_rows"]
    if leftover["d1_rows"]:
        problems.append(f"engram D1 duplicates remain: {leftover['d1_rows']}")
    checks["watermarks_missing_row"] = leftover["watermarks_missing_row_now"]
    if leftover["watermarks_missing_row_now"]:
        problems.append(f"watermarks pointing to a missing row: {leftover['watermarks_missing_row_now']}")

    conn = open_db(db_dir, readonly=True)
    try:
        ic = conn.execute("PRAGMA integrity_check").fetchone()[0]
        checks["engram_integrity_check"] = ic
        if ic != "ok":
            problems.append(f"engram integrity_check: {ic}")
    finally:
        conn.close()

    aconn = _open_archive(db_dir, readonly=False)
    if aconn is None:
        return {"ok": not problems, "problems": problems, "checks": checks}
    try:
        a_counts = plan_archive(db_dir, with_d2=False)["counts"]
        checks["archive_d1_remaining"] = a_counts["d1_rows"]
        if a_counts["d1_rows"]:
            problems.append(f"archive D1 duplicates remain: {a_counts['d1_rows']}")
        turns = int(aconn.execute("SELECT COUNT(*) FROM turns").fetchone()[0])
        # external-content FTS 의 COUNT 는 content 테이블을 읽는다. 실제 색인 문서 수는 docsize 로 센다.
        fts_docs = int(aconn.execute("SELECT COUNT(*) FROM turns_fts_docsize").fetchone()[0])
        checks["archive_turns"] = turns
        checks["archive_fts_docs"] = fts_docs
        if fts_docs != turns:
            problems.append(f"FTS docs {fts_docs} != turns {turns}")
        try:
            # integrity-check 는 가상 테이블 명령이라 쓰기 가능 연결이 필요하다(내용은 바꾸지 않는다).
            aconn.execute("INSERT INTO turns_fts(turns_fts) VALUES('integrity-check')")
            checks["archive_fts_integrity"] = "ok"
        except sqlite3.Error as exc:
            checks["archive_fts_integrity"] = "failed"
            problems.append(f"FTS integrity-check: {type(exc).__name__}")
        aic = aconn.execute("PRAGMA integrity_check").fetchone()[0]
        checks["archive_integrity_check"] = aic
        if aic != "ok":
            problems.append(f"archive integrity_check: {aic}")
    finally:
        aconn.close()
    return {"ok": not problems, "problems": problems, "checks": checks}

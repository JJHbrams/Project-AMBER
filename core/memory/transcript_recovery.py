"""transcript 에서 누락된 사용자 턴을 engram.db / archive.db 로 복구하는 엔진.

배경: transcript_capture 가 블록 목록 형태의 user 줄(Orca·Claude 데스크톱 앱)을
버려서, 그런 세션은 messages 에 user 가 0 이었고 자동 체크포인트에서 영구 탈락했다.
파서를 고친 뒤에도 이미 놓친 턴은 transcript 에만 남아 있다 - 이 모듈이 되살린다.

설계 원칙
- 모든 DB 접근은 db_dir 인자로 한다. 기본 경로를 추정하지 않는다.
- plan(읽기 전용) -> apply(세션 단위 재작성) -> verify. 보고서에는 메시지 본문을 넣지 않는다.
- 세션 안의 messages 는 transcript (시각, 줄번호) 순서로 id 를 다시 매긴다. 체크포인트
  워터마크(last_message_id)가 id 를 가리키므로 같은 트랜잭션에서 함께 옮긴다.
- 아카이브 id 는 다시 매기지 않는다(soft pointer). INSERT OR IGNORE 로 덧붙이기만 한다.
"""

from __future__ import annotations

import bisect
import re
import shutil
import socket
import sqlite3
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from core.common.sanitizer import sanitize
from core.memory.transcript_capture import (
    extract_turn_record,
    is_engram_internal_project_dir,
    redact_secrets,
)

DEFAULT_OVERLAY_PORT = 17384
# stm_promoter 의 자동 체크포인트 판정과 같은 값(보고용 예측에만 쓴다).
CHECKPOINT_MIN_USER_TURNS = 5
CHECKPOINT_IDLE_SECONDS = 1800
CHECKPOINT_STALE_SECONDS = 6 * 3600

_SID_RE = re.compile(r'"sessionId"\s*:\s*"([^"]+)"')


# -- transcript 읽기 ----------------------------------------------------------


@dataclass
class TRec:
    uuid: Optional[str]
    role: str
    text: str
    ts_raw: Optional[str]
    epoch: float
    cwd: str
    order: Tuple[int, int]  # (파일 번호, 줄 번호)
    key: str = ""  # live 경로와 같은 변환을 거친 텍스트


def _parse_epoch(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def live_message_text(text: str) -> str:
    """overlay 캡처(redact) 후 save_message(sanitize 4000)가 messages 에 남기는 형태."""
    return sanitize(redact_secrets(text), max_length=4000)


def discover_transcripts(projects_root: Path) -> List[Path]:
    if not projects_root.is_dir():
        return []
    files: List[Path] = []
    for project_dir in sorted(projects_root.iterdir()):
        if not project_dir.is_dir() or is_engram_internal_project_dir(project_dir):
            continue
        files.extend(sorted(project_dir.glob("*.jsonl")))
    return files


def load_transcript_records(files: Sequence[Path], wanted: Iterable[str]) -> Dict[str, List[TRec]]:
    """wanted 에 있는 sessionId 의 턴만, (시각, 줄번호) 순으로 돌려준다.

    sessionId 는 파일 이름이 아니라 줄에서 읽는다(재개된 대화는 옛 줄을 새 파일에
    품는다). 같은 uuid 가 여러 파일에 있으면 먼저 본 것 하나만 쓴다.
    """
    wanted_set = set(wanted)
    out: Dict[str, List[TRec]] = defaultdict(list)
    seen: set = set()
    for file_no, path in enumerate(files):
        last_epoch = 0.0
        try:
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line_no, line in enumerate(handle):
                m = _SID_RE.search(line)
                if not m or m.group(1) not in wanted_set:
                    continue
                rec = extract_turn_record(line)
                if not rec:
                    continue
                sid = rec.get("session_uuid") or m.group(1)
                if sid not in wanted_set:
                    continue
                uuid = rec.get("uuid")
                if uuid:
                    if uuid in seen:
                        continue
                    seen.add(uuid)
                epoch = _parse_epoch(rec.get("timestamp"))
                if epoch is None:
                    epoch = last_epoch
                else:
                    last_epoch = epoch
                out[sid].append(TRec(
                    uuid=uuid, role=rec["role"], text=rec["text"], ts_raw=rec.get("timestamp"),
                    epoch=epoch, cwd=rec.get("cwd") or "", order=(file_no, line_no),
                    key=live_message_text(rec["text"]),
                ))
    for recs in out.values():
        recs.sort(key=lambda r: (r.epoch, r.order))
    return dict(out)


# -- 계획 ---------------------------------------------------------------------


@dataclass
class Item:
    """세션의 최종 messages 한 행. old_id 가 None 이면 복구 행."""
    old_id: Optional[int]
    role: str
    content: str
    timestamp: Optional[str]
    source_cwd: str
    source_uuid: Optional[str]
    trec: Optional[TRec] = None
    tag_uuid: bool = False  # 기존 행에 uuid 를 새로 붙인다


@dataclass
class SessionPlan:
    session_id: int
    scope_key: str
    native_id: str
    open: bool
    transcript_found: bool = True
    existing_user: int = 0
    existing_assistant: int = 0
    recover_n: int = 0
    recover_user: int = 0
    reorder_n: int = 0
    duplicate_n: int = 0
    tag_n: int = 0
    unmapped_n: int = 0  # 그룹 단위 값을 그룹 첫 세션에 싣는다
    watermark_old: int = 0
    watermark_new: int = 0
    processing_claim: bool = False
    checkpoint_after: bool = False
    final: List[Item] = field(default_factory=list)
    existing_ids: List[int] = field(default_factory=list)
    status: str = "noop"  # noop | todo | skipped_processing | no_transcript

    @property
    def rewrite(self) -> bool:
        return self.recover_n > 0 or self.reorder_n > 0

    def public(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "scope_key": self.scope_key,
            "native_id": self.native_id[:8],
            "state": "open" if self.open else "closed",
            "status": self.status,
            "transcript_found": self.transcript_found,
            "existing_user": self.existing_user,
            "existing_assistant": self.existing_assistant,
            "recover": self.recover_n,
            "recover_user": self.recover_user,
            "reorder": self.reorder_n,
            "duplicate": self.duplicate_n,
            "tag": self.tag_n,
            "unmapped": self.unmapped_n,
            "watermark_old": self.watermark_old,
            "watermark_new": self.watermark_new,
            "checkpoint_candidate_after": self.checkpoint_after,
        }


@dataclass
class Plan:
    db_dir: str
    sessions: List[SessionPlan] = field(default_factory=list)
    # archive 로 덧붙일 턴: (session_id 또는 None, scope_key, TRec)
    archive_rows: List[Tuple[Optional[int], str, TRec]] = field(default_factory=list)
    skipped_no_native: int = 0
    uuid_conflicts: int = 0
    unmapped_total: int = 0

    def todo(self) -> List[SessionPlan]:
        return [s for s in self.sessions if s.status == "todo"]

    def totals(self) -> Dict[str, Any]:
        return {
            "sessions_considered": len(self.sessions),
            "sessions_todo": len(self.todo()),
            "recover": sum(s.recover_n for s in self.sessions if s.status == "todo"),
            "reorder": sum(s.reorder_n for s in self.sessions if s.status == "todo"),
            "tag": sum(s.tag_n for s in self.sessions if s.status == "todo"),
            "duplicate": sum(s.duplicate_n for s in self.sessions),
            "unmapped": self.unmapped_total,
            "skipped_processing": sum(1 for s in self.sessions if s.status == "skipped_processing"),
            "no_transcript": sum(1 for s in self.sessions if s.status == "no_transcript"),
            "no_native_id": self.skipped_no_native,
            "uuid_conflicts": self.uuid_conflicts,
            "archive_rows": len(self.archive_rows),
        }

    def report(self) -> Dict[str, Any]:
        """본문 없는 보고서. 숫자, id, 상태만 담는다."""
        return {"db_dir": self.db_dir, "totals": self.totals(),
                "sessions": [s.public() for s in self.sessions]}


def engram_db_path(db_dir: Path) -> Path:
    return Path(db_dir) / "engram.db"


def open_db(db_dir: Path, *, readonly: bool) -> sqlite3.Connection:
    path = engram_db_path(db_dir)
    if readonly:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30.0)
    else:
        conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    if not readonly:
        conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


_SQL_EMPTY = chr(39) * 2  # SQL 빈 문자열 리터럴


def ensure_source_uuid(conn: sqlite3.Connection) -> None:
    """db.py 마이그레이션과 같은 두 문장. 복구가 새 컬럼을 요구해서 여기서도 보장한다."""
    if "source_uuid" not in _columns(conn, "messages"):
        conn.execute("ALTER TABLE messages ADD COLUMN source_uuid TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_source_uuid "
        f"ON messages(source_uuid) WHERE source_uuid IS NOT NULL AND source_uuid <> {_SQL_EMPTY}"
    )


def _match_group(sessions: List[Dict[str, Any]], recs: List[TRec], outside_uuids: set):
    """한 native id 에 속한 세션들의 기존 행을 transcript 턴에 맞춘다.

    반환: claimed {turn index: (session_id, row_id)}, row_claim {row_id: turn index}.
    """
    by_uuid = {r.uuid: i for i, r in enumerate(recs) if r.uuid and r.uuid not in outside_uuids}
    claimed: Dict[int, Tuple[int, int]] = {}
    row_claim: Dict[int, int] = {}

    # 1) uuid - 신원이 곧 증거다.
    for s in sessions:
        for row in s["rows"]:
            u = row["source_uuid"]
            if u and u in by_uuid and by_uuid[u] not in claimed:
                claimed[by_uuid[u]] = (s["id"], row["id"])
                row_claim[row["id"]] = by_uuid[u]

    # 2) (role, 변환된 텍스트) 순서 보존 탐욕 - uuid 없는 행만.
    positions: Dict[Tuple[str, str], List[int]] = defaultdict(list)
    for i, r in enumerate(recs):
        if not (r.uuid and r.uuid in outside_uuids):
            positions[(r.role, r.key)].append(i)
    for s in sessions:
        pointer = -1
        for row in s["rows"]:
            if row["id"] in row_claim:
                pointer = row_claim[row["id"]]
                continue
            if row["source_uuid"] or row["role"] not in ("user", "assistant"):
                continue
            cand = positions.get((row["role"], row["content"]))
            if not cand:
                continue
            hit = None
            start = bisect.bisect_right(cand, pointer)
            for i in list(cand[start:]) + list(cand[:start]):
                if i not in claimed:
                    hit = i
                    break
            if hit is None:
                continue
            claimed[hit] = (s["id"], row["id"])
            row_claim[row["id"]] = hit
            pointer = hit
    return claimed, row_claim


def _assign_missing(n: int, claimed: Dict[int, Tuple[int, int]]) -> Dict[int, Optional[int]]:
    """빠진 턴 -> 세션. 바로 다음 매칭 행의 세션, 없으면 직전, 둘 다 없으면 None."""
    nxt: List[Optional[int]] = [None] * n
    cur: Optional[int] = None
    for i in range(n - 1, -1, -1):
        if i in claimed:
            cur = claimed[i][0]
        nxt[i] = cur
    out: Dict[int, Optional[int]] = {}
    prev: Optional[int] = None
    for i in range(n):
        if i in claimed:
            prev = claimed[i][0]
            continue
        out[i] = nxt[i] if nxt[i] is not None else prev
    return out


def _order_session(rows: List[Dict[str, Any]], row_claim: Dict[int, int],
                   recovered: List[int], recs: List[TRec], session_ts_floor: Optional[str]):
    """세션의 최종 행 순서. 매칭, 복구 행은 transcript 순, 나머지는 바로 앞 이웃 뒤."""
    from core.memory.store import _normalize_source_ts

    head: List[Item] = []
    attached: Dict[int, List[Item]] = defaultdict(list)  # 앵커 turn index -> 뒤따르는 행
    anchors: List[Tuple[int, Item]] = []
    last_anchor: Optional[int] = None
    for row in rows:
        ti = row_claim.get(row["id"])
        item = Item(
            old_id=row["id"], role=row["role"], content=row["content"],
            timestamp=row["timestamp"], source_cwd=row["source_cwd"] or "",
            source_uuid=row["source_uuid"] or None,
        )
        if ti is not None:
            u = recs[ti].uuid
            if not item.source_uuid and u:
                item.source_uuid = u
                item.tag_uuid = True
            item.trec = recs[ti]
            anchors.append((ti, item))
            last_anchor = ti
        elif last_anchor is None:
            head.append(item)
        else:
            attached[last_anchor].append(item)
    for ti in recovered:
        r = recs[ti]
        anchors.append((ti, Item(
            old_id=None, role=r.role, content=live_message_text(r.text),
            timestamp=_normalize_source_ts(r.ts_raw), source_cwd=r.cwd,
            source_uuid=r.uuid, trec=r,
        )))
    anchors.sort(key=lambda p: p[0])  # turn index 는 이미 (시각, 줄번호) 순
    final: List[Item] = list(head)
    for ti, item in anchors:
        final.append(item)
        final.extend(attached.get(ti, []))
    # 시각 없는 복구 행은 앞 행의 시각을 물려받는다(없으면 세션 시작 시각).
    prev_ts = session_ts_floor
    for item in final:
        if item.timestamp is None:
            item.timestamp = prev_ts
        else:
            prev_ts = item.timestamp
    return final


def _reorder_count(existing_ids: List[int], final: List[Item]) -> int:
    rank_final = [it.old_id for it in final if it.old_id is not None]
    return sum(1 for a, b in zip(existing_ids, rank_final) if a != b)


def _pos_after(watermark: int, final: List[Item]) -> int:
    """워터마크 이후 구간이 시작되는 final 인덱스."""
    pos = 0
    for i, it in enumerate(final):
        if it.old_id is not None and it.old_id <= watermark:
            pos = i + 1
    return pos


def remap_watermark(old_w: int, id_map: Dict[int, int]) -> int:
    """new_W = map[W]. W 가 사라졌으면 W 이하 기존 행들의 새 id 중 최대, 없으면 0."""
    if old_w <= 0:
        return 0
    if old_w in id_map:
        return id_map[old_w]
    below = [new for old, new in id_map.items() if old <= old_w]
    return max(below) if below else 0


def _eligible(final: List[Item], start: int, open_: bool, now: datetime) -> bool:
    """복구 후 자동 체크포인트 후보가 되는가(stm_promoter 판정의 사본)."""
    if not open_:
        return False
    after = final[start:][-200:]
    if not after or after[-1].role != "assistant":
        return False
    if sum(1 for it in after if it.role == "user") < CHECKPOINT_MIN_USER_TURNS:
        return False
    try:
        idle = (now - datetime.fromisoformat(after[-1].timestamp or "")).total_seconds()
    except (TypeError, ValueError):
        return False
    return CHECKPOINT_IDLE_SECONDS <= idle <= CHECKPOINT_STALE_SECONDS


def _table_names(conn: sqlite3.Connection) -> set:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _load_groups(conn, plan: Plan, tables: set, session_ids):
    sess_rows = conn.execute(
        "SELECT id, scope_key, started_at, ended_at, native_session_id FROM sessions ORDER BY id"
    ).fetchall()
    wanted_ids = set(session_ids or [])
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for s in sess_rows:
        if wanted_ids and s["id"] not in wanted_ids:
            continue
        native = (s["native_session_id"] or "").strip()
        if not native:
            plan.skipped_no_native += 1
            continue
        groups[native].append({"id": s["id"], "scope": s["scope_key"] or "",
                               "open": s["ended_at"] is None, "started": s["started_at"]})
    return groups


def _next_id_floor(conn, tables: set) -> int:
    max_id = conn.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
    seq = 0
    if "sqlite_sequence" in tables:
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'").fetchone()
        seq = int(row[0]) if row else 0
    return max(int(max_id), seq)


def _db_uuid_owners(conn, has_uuid: bool) -> Dict[str, int]:
    owners: Dict[str, int] = {}
    if has_uuid:
        sql = ("SELECT source_uuid, session_id FROM messages "
               f"WHERE source_uuid IS NOT NULL AND source_uuid <> {_SQL_EMPTY}")
        for r in conn.execute(sql):
            owners[r["source_uuid"]] = r["session_id"]
    return owners


def _plan_session(conn, tables: set, s: Dict[str, Any], native: str, recs: List[TRec],
                  row_claim: Dict[int, int], recovered: List[int], unmapped_n: int,
                  group_keys: set, now: datetime) -> SessionPlan:
    existing_ids = [r["id"] for r in s["rows"]]
    final = _order_session(s["rows"], row_claim, recovered, recs, s["started"])
    sp = SessionPlan(
        session_id=s["id"], scope_key=s["scope"], native_id=native, open=s["open"],
        existing_user=sum(1 for r in s["rows"] if r["role"] == "user"),
        existing_assistant=sum(1 for r in s["rows"] if r["role"] == "assistant"),
        recover_n=len(recovered),
        recover_user=sum(1 for ti in recovered if recs[ti].role == "user"),
        reorder_n=_reorder_count(existing_ids, final),
        duplicate_n=sum(1 for r in s["rows"] if r["id"] not in row_claim
                        and (r["role"], r["content"]) in group_keys),
        tag_n=sum(1 for it in final if it.tag_uuid),
        unmapped_n=unmapped_n,
        final=final, existing_ids=existing_ids,
    )
    cp = conn.execute("SELECT last_message_id FROM session_checkpoints WHERE session_id=?",
                      (s["id"],)).fetchone()
    sp.watermark_old = int(cp["last_message_id"]) if cp else 0
    sp.watermark_new = sp.watermark_old
    if "session_checkpoint_claims" in tables:
        sql = "SELECT 1 FROM session_checkpoint_claims WHERE session_id=? AND status='processing'"
        sp.processing_claim = bool(conn.execute(sql, (s["id"],)).fetchone())
    if sp.processing_claim:
        sp.status = "skipped_processing"
    elif sp.rewrite or sp.tag_n:
        sp.status = "todo"
    return sp


def build_plan(db_dir: Path, projects_root: Path, *, session_ids: Optional[Sequence[int]] = None,
               now: Optional[datetime] = None) -> Plan:
    """읽기 전용. DB 에 아무것도 쓰지 않는다."""
    now = now or datetime.now()
    plan = Plan(db_dir=str(db_dir))
    conn = open_db(db_dir, readonly=True)
    try:
        tables = _table_names(conn)
        has_uuid = "source_uuid" in _columns(conn, "messages")
        uuid_col = "source_uuid" if has_uuid else "NULL AS source_uuid"
        groups = _load_groups(conn, plan, tables, session_ids)
        db_uuids = _db_uuid_owners(conn, has_uuid)
        next_id = _next_id_floor(conn, tables)
        transcripts = load_transcript_records(discover_transcripts(projects_root), groups.keys())

        for native, sessions in groups.items():
            recs = transcripts.get(native)
            for s in sessions:
                s["rows"] = [dict(r) for r in conn.execute(
                    f"SELECT id, role, content, timestamp, source_cwd, {uuid_col} "
                    "FROM messages WHERE session_id=? ORDER BY id", (s["id"],))]
            if not recs:
                for s in sessions:
                    plan.sessions.append(SessionPlan(
                        session_id=s["id"], scope_key=s["scope"], native_id=native, open=s["open"],
                        transcript_found=False, status="no_transcript",
                        existing_user=sum(1 for r in s["rows"] if r["role"] == "user"),
                        existing_assistant=sum(1 for r in s["rows"] if r["role"] == "assistant"),
                    ))
                continue

            group_session_ids = {s["id"] for s in sessions}
            outside = {u for u, sid in db_uuids.items() if sid not in group_session_ids}
            plan.uuid_conflicts += sum(1 for r in recs if r.uuid and r.uuid in outside)
            claimed, row_claim = _match_group(sessions, recs, outside)
            missing = _assign_missing(len(recs), claimed)
            group_keys = {(r.role, r.key) for r in recs}

            recovered_by_session: Dict[int, List[int]] = defaultdict(list)
            unmapped: List[int] = []
            for ti, sid in missing.items():
                if recs[ti].uuid and recs[ti].uuid in outside:
                    continue
                if sid is None:
                    unmapped.append(ti)
                else:
                    recovered_by_session[sid].append(ti)
            plan.unmapped_total += len(unmapped)

            for n, s in enumerate(sessions):
                recovered = recovered_by_session.get(s["id"], [])
                sp = _plan_session(conn, tables, s, native, recs, row_claim, recovered,
                                   len(unmapped) if n == 0 else 0, group_keys, now)
                if sp.status == "todo":
                    if sp.rewrite:
                        # 새 id 는 AUTOINCREMENT 가 이어서 매긴다 - 예측 가능하다.
                        id_map = {it.old_id: next_id + pos + 1
                                  for pos, it in enumerate(sp.final) if it.old_id is not None}
                        next_id += len(sp.final)
                        sp.watermark_new = remap_watermark(sp.watermark_old, id_map)
                    pos = {it.old_id: i for i, it in enumerate(sp.final) if it.old_id is not None}
                    start = (pos[sp.watermark_old] + 1 if sp.watermark_old in pos
                             else _pos_after(sp.watermark_old, sp.final))
                    sp.checkpoint_after = _eligible(sp.final, start, s["open"], now)
                    for ti in recovered:
                        plan.archive_rows.append((s["id"], s["scope"], recs[ti]))
                plan.sessions.append(sp)
            for ti in unmapped:
                plan.archive_rows.append((None, sessions[0]["scope"], recs[ti]))
    finally:
        conn.close()
    return plan


# -- 사전 점검 / 백업 ----------------------------------------------------------


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return True
    except OSError:
        return False


def _overlay_process_running() -> bool:
    try:
        import psutil  # type: ignore

        for p in psutil.process_iter(["name"]):
            if "engram-overlay" in (p.info.get("name") or "").lower():
                return True
        return False
    except ImportError:
        pass
    try:
        out = subprocess.run(["tasklist"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "engram-overlay" in out.lower()


def preflight(db_dir: Path, backup_parent: Path, *, port: int = DEFAULT_OVERLAY_PORT,
              port_probe: Callable[[int], bool] = _port_open,
              process_probe: Callable[[], bool] = _overlay_process_running) -> Dict[str, Any]:
    """apply 가능 여부. problems 가 비어 있어야 쓴다."""
    problems: List[str] = []
    if port_probe(port):
        problems.append(f"overlay STM port {port} is responding")
    if process_probe():
        problems.append("engram-overlay process is running")
    size = 0
    for name in ("engram.db", "engram.db-wal", "archive.db", "archive.db-wal"):
        f = Path(db_dir) / name
        if f.exists():
            size += f.stat().st_size
    need = int(size * 1.2) + 64 * 1024 * 1024
    probe = Path(backup_parent)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    if free < need:
        problems.append(f"insufficient free space: need {need}, free {free}")
    if not engram_db_path(db_dir).exists():
        problems.append("engram.db not found in db-dir")
    return {"ok": not problems, "problems": problems, "free_bytes": free, "need_bytes": need}


def backup(db_dir: Path, backup_dir: Path) -> Dict[str, Any]:
    backup_dir.mkdir(parents=True, exist_ok=True)
    result: Dict[str, Any] = {"dir": str(backup_dir), "files": {}}
    for name in ("engram.db", "archive.db"):
        src_path = Path(db_dir) / name
        if not src_path.exists():
            continue
        dst_path = backup_dir / name
        src = sqlite3.connect(str(src_path), timeout=30.0)
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
            check = dst.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            dst.close()
            src.close()
        if check != "ok":
            raise RuntimeError(f"backup quick_check failed for {name}: {check}")
        result["files"][name] = {"bytes": dst_path.stat().st_size, "quick_check": check}
    return result


# -- 적용 ---------------------------------------------------------------------


def _remap_claims(conn, session_id: int, id_map: Dict[int, int]) -> None:
    """completed 클레임은 같은 규칙으로 옮기고, failed 는 버린다(재시도 표식일 뿐)."""
    claims = conn.execute(
        "SELECT last_message_id FROM session_checkpoint_claims WHERE session_id=? AND status=?",
        (session_id, "completed")).fetchall()
    conn.execute("DELETE FROM session_checkpoint_claims WHERE session_id=?", (session_id,))
    for c in claims:
        conn.execute(
            "INSERT OR IGNORE INTO session_checkpoint_claims"
            "(session_id,last_message_id,claim_id,status,claimed_at) VALUES(?,?,?,?,?)",
            (session_id, remap_watermark(int(c[0]), id_map),
             f"recovered-{session_id}-{c[0]}", "completed", datetime.now().timestamp()),
        )


def _apply_session(conn: sqlite3.Connection, sp: SessionPlan) -> Dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        busy = conn.execute(
            "SELECT 1 FROM session_checkpoint_claims WHERE session_id=? AND status=?",
            (sp.session_id, "processing")).fetchone()
        if busy:
            conn.execute("ROLLBACK")
            return {"session_id": sp.session_id, "applied": False, "reason": "processing_claim"}
        cur_ids = [r[0] for r in conn.execute(
            "SELECT id FROM messages WHERE session_id=? ORDER BY id", (sp.session_id,))]
        if cur_ids != sp.existing_ids:
            conn.execute("ROLLBACK")
            return {"session_id": sp.session_id, "applied": False, "reason": "changed_since_plan"}

        new_w = sp.watermark_old
        if sp.rewrite:
            id_map: Dict[int, int] = {}
            conn.execute("DELETE FROM messages WHERE session_id=?", (sp.session_id,))
            for it in sp.final:
                cur = conn.execute(
                    "INSERT INTO messages (session_id, role, content, timestamp, source_cwd, source_uuid) "
                    "VALUES (?,?,?,?,?,?)",
                    (sp.session_id, it.role, it.content, it.timestamp, it.source_cwd or "", it.source_uuid),
                )
                if it.old_id is not None:
                    id_map[it.old_id] = int(cur.lastrowid)
            new_w = remap_watermark(sp.watermark_old, id_map)
            conn.execute("UPDATE session_checkpoints SET last_message_id=? WHERE session_id=?",
                         (new_w, sp.session_id))
            _remap_claims(conn, sp.session_id, id_map)
        else:
            for it in sp.final:
                if it.tag_uuid:
                    conn.execute("UPDATE messages SET source_uuid=? WHERE id=?", (it.source_uuid, it.old_id))
        conn.execute("COMMIT")
        return {"session_id": sp.session_id, "applied": True, "watermark_new": new_w}
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _apply_archive(db_dir: Path, plan: Plan) -> Dict[str, int]:
    from core.context.project_scope import resolve_project_tag
    from core.memory.store import _normalize_source_ts
    from core.storage import archive

    if not plan.archive_rows:
        return {"inserted": 0, "ignored": 0}
    archive.initialize_archive(db_dir)
    conn = archive.get_archive_connection(db_dir)
    inserted = ignored = 0
    cols = "session_id, scope_key, role, content, source_uuid, project_key"
    try:
        with conn:
            for sid, scope, r in plan.archive_rows:
                text = redact_secrets(r.text)
                if not text.strip():
                    continue
                ts = _normalize_source_ts(r.ts_raw)
                project = resolve_project_tag(r.cwd) if r.cwd else ""
                if ts:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO turns (session_id, scope_key, role, content, source_uuid, ts, project_key) "
                        "VALUES (?,?,?,?,?,?,?)", (sid, scope, r.role, text, r.uuid, ts, project))
                else:
                    cur = conn.execute(
                        f"INSERT OR IGNORE INTO turns ({cols}) VALUES (?,?,?,?,?,?)",
                        (sid, scope, r.role, text, r.uuid, project))
                if cur.rowcount:
                    inserted += 1
                else:
                    ignored += 1
    finally:
        conn.close()
    return {"inserted": inserted, "ignored": ignored}


def apply_plan(db_dir: Path, plan: Plan) -> Dict[str, Any]:
    conn = open_db(db_dir, readonly=False)
    results: List[Dict[str, Any]] = []
    try:
        ensure_source_uuid(conn)
        for sp in plan.todo():
            results.append(_apply_session(conn, sp))
    finally:
        conn.close()
    return {"sessions": results, "archive": _apply_archive(db_dir, plan)}


# -- 검증 ---------------------------------------------------------------------


def verify(db_dir: Path, projects_root: Path, plan: Plan, apply_result: Dict[str, Any],
           *, session_ids: Optional[Sequence[int]] = None) -> Dict[str, Any]:
    """역전 0, 예정 수 일치, quick_check, 재실행 0."""
    problems: List[str] = []
    applied = {r["session_id"]: r for r in apply_result["sessions"]}
    conn = open_db(db_dir, readonly=True)
    try:
        qc = conn.execute("PRAGMA quick_check").fetchone()[0]
        if qc != "ok":
            problems.append(f"quick_check: {qc}")
        for sp in plan.todo():
            res = applied.get(sp.session_id)
            if not res or not res.get("applied"):
                reason = (res or {}).get("reason", "missing")
                problems.append(f"session {sp.session_id} not applied: {reason}")
                continue
            n = conn.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (sp.session_id,)).fetchone()[0]
            if n != len(sp.final):
                problems.append(f"session {sp.session_id} count {n} != planned {len(sp.final)}")
    finally:
        conn.close()
    rerun = build_plan(db_dir, projects_root, session_ids=session_ids)
    leftover = rerun.totals()
    if leftover["recover"] or leftover["reorder"] or leftover["tag"]:
        problems.append("rerun not clean: recover=%d reorder=%d tag=%d" % (
            leftover["recover"], leftover["reorder"], leftover["tag"]))
    # 재계획의 reorder 가 0 이면 transcript 순서와 어긋난 매칭 행이 없다(역전 0).
    return {"ok": not problems, "problems": problems, "rerun_totals": leftover,
            "inversions": leftover["reorder"]}

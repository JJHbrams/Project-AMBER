"""
에피소드 기억 저장 및 검색 + 스코프 기반 단기/임시 메모리 유틸.
"""

import re
import threading
import concurrent.futures
import logging
from datetime import datetime, timezone
from typing import Any, List, Optional, Dict

from core.storage.db import get_connection
from core.storage.archive import append_turn as archive_append_turn
from core.common.sanitizer import sanitize
from core.context.project_scope import resolve_project_tag
from core.memory.transcript_capture import redact_secrets
from core.config.runtime_config import get_cfg_value, get_default_fallback_scope_key
from core.context.project_scope import resolve_kg_node_id, resolve_project_key
from core.memory.daily_checkpoint import append_session_close_daily_note

DEFAULT_SCOPE_KEY = get_default_fallback_scope_key()
DEFAULT_PROJECT_KEY = "general"

# ThreadPoolExecutor for async EpisodeNode embedding (singleton)
# _embed_semaphore: 동시 큐 깊이를 50으로 제한 — 초과 시 task drop (OOM 방지)
_embed_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="engram_embed")
_embed_semaphore = threading.BoundedSemaphore(50)


def _submit_embed_task(*args) -> None:
    """임베딩 task를 executor에 submit. 큐가 꽉 찼으면 drop."""
    if not _embed_semaphore.acquire(blocking=False):
        return

    def _wrapped():
        try:
            _async_upsert_episode(*args)
        finally:
            _embed_semaphore.release()

    _embed_executor.submit(_wrapped)


def _normalize_project_keys(keys: Optional[List[str]]) -> List[str]:
    """project_keys 목록을 정규화한다. 비어있으면 ['general'] 반환."""
    if not keys:
        return [DEFAULT_PROJECT_KEY]
    safe = [sanitize(k, max_length=100).strip() for k in keys]
    safe = [k for k in safe if k]
    return safe if safe else [DEFAULT_PROJECT_KEY]


def create_session(scope_key: Optional[str] = None, project_keys: Optional[List[str]] = None, continued_from_session_id: Optional[int] = None, journal_provenance: str = "") -> int:
    """스코프와 연관 프로젝트를 지정해 세션을 생성한다.
    project_keys가 비어있으면 'general'로 기록된다."""
    normalized_scope = _normalize_scope_key(scope_key)
    norm_keys = _normalize_project_keys(project_keys)
    conn = get_connection()
    if continued_from_session_id is not None:
        parent = conn.execute(
            "SELECT 1 FROM sessions WHERE id=? AND scope_key=? AND ended_at IS NOT NULL",
            (continued_from_session_id, normalized_scope),
        ).fetchone()
        if not parent:
            conn.close()
            raise ValueError("continued_from_session_id must be an ended session in the same scope")
    cursor = conn.execute(
        "INSERT INTO sessions (scope_key, continued_from_session_id, journal_provenance) VALUES (?, ?, ?)",
        (normalized_scope, continued_from_session_id, journal_provenance),
    )
    session_id = cursor.lastrowid
    for key in norm_keys:
        conn.execute(
            "INSERT OR IGNORE INTO session_projects (session_id, project_key) VALUES (?, ?)",
            (session_id, key),
        )
    conn.commit()
    conn.close()
    return int(session_id)


def set_session_journal_provenance(session_id: int, provenance: str) -> bool:
    """Mark a session only from a trusted lifecycle owner, never a request hint."""
    if provenance not in {"root_bootstrap", "root_cli", "bubble"}:
        return False
    conn = get_connection()
    try:
        with conn:
            return bool(conn.execute(
                "UPDATE sessions SET journal_provenance=? WHERE id=? AND ended_at IS NULL "
                "AND journal_provenance=''",
                (provenance, session_id),
            ).rowcount)
    finally:
        conn.close()


def session_has_external_journal_eligibility(session_id: int) -> bool:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT journal_provenance FROM sessions WHERE id=?",
            (session_id,),
        ).fetchone()
        return bool(row and row["journal_provenance"] in {"root_bootstrap", "root_cli", "bubble"})
    finally:
        conn.close()


def close_session(session_id: int, summary: str = "", open_intents: str = "", progress: str = "", origin: str = "automatic", project_key_override: str = "", project_node_id_override: str | None = None, project_label_override: str = "") -> None:
    """Close STM and record its idempotent managed daily-note entry.

    This is deliberately the shared close coordinator for MCP fallback, the STM
    HTTP endpoint/watchdog, and the bubble bridge.  A failed note integration
    must never turn a successfully closed STM session into an endpoint failure.
    """
    conn = get_connection()
    row = conn.execute(
        "SELECT scope_key, ended_at FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    project_rows = conn.execute(
        "SELECT project_key FROM session_projects WHERE session_id = ? "
        "ORDER BY project_key",
        (session_id,),
    ).fetchall()
    message_rows = conn.execute(
        "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id",
        (session_id,),
    ).fetchall()
    with conn:
        update = conn.execute(
            "UPDATE sessions SET ended_at=datetime('now','localtime'), summary=? "
            "WHERE id=? AND ended_at IS NULL",
            (sanitize(summary, max_length=500) if summary else None, session_id),
        )
    conn.close()

    if not row:
        return
    # A concurrent closer that observed the session before it was closed must
    # not race the successful closer into a duplicate file append.  Later
    # retries see ``ended_at`` and are allowed through for recovery.
    if not row["ended_at"] and update.rowcount != 1:
        return
    try:
        scope_key = str(row["scope_key"] or "")
        project_key = project_key_override or next(
            (str(item["project_key"]) for item in project_rows if item["project_key"] != "general"),
            str(project_rows[0]["project_key"]) if project_rows else "",
        )
        # A direct STM caller may not have supplied session_projects.  Project
        # scopes still contain enough context to link the managed daily note.
        if not project_key and scope_key.startswith("project:"):
            project_key = scope_key.removeprefix("project:")
        note_time = datetime.now().astimezone()
        if row["ended_at"]:
            try:
                note_time = datetime.fromisoformat(str(row["ended_at"])).astimezone()
            except ValueError:
                pass
        append_session_close_daily_note(
            session_id=session_id,
            now=note_time,
            summary=summary,
            open_intents=open_intents,
            progress=progress,
            transcript=[{"role": item["role"], "content": item["content"]} for item in message_rows],
            automatic=origin != "explicit",
            scope_key=scope_key,
            project_key=project_key,
            project_label=project_label_override,
            project_node_id=project_node_id_override or (resolve_kg_node_id(project_key) if project_key else None),
        )
    except Exception:
        # Session closure is the durable operation; daily-note availability is
        # an auxiliary integration and can be retried safely with the marker.
        logging.getLogger(__name__).exception("session close daily note 기록 실패: id=%s", session_id)


def link_session_projects(session_id: int, project_keys: List[str]) -> None:
    """기존 세션에 프로젝트 연관을 추가한다 (중복은 무시)."""
    norm_keys = _normalize_project_keys(project_keys)
    conn = get_connection()
    with conn:
        for key in norm_keys:
            conn.execute(
                "INSERT OR IGNORE INTO session_projects (session_id, project_key) VALUES (?, ?)",
                (session_id, key),
            )
    conn.close()


def get_session_projects(session_id: int) -> List[str]:
    """세션에 연관된 프로젝트 키 목록을 반환한다."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT project_key FROM session_projects WHERE session_id = ? ORDER BY project_key",
        (session_id,),
    ).fetchall()
    conn.close()
    return [r["project_key"] for r in rows]


def _normalize_source_ts(source_ts: Optional[str]) -> Optional[str]:
    """transcript 의 ISO UTC timestamp 를 아카이브의 localtime 포맷으로 맞춘다.

    기존 행들이 datetime('now','localtime') 로 들어가 있어서, UTC 를 그대로 쓰면
    같은 테이블 안에서 9시간 어긋난 두 시간대가 섞인다. 정렬이 깨지면 앵커+스크롤
    조회가 엉뚱한 구간을 집는다.
    """
    if not source_ts:
        return None
    try:
        raw = source_ts.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def save_message(session_id: int, role: str, content: str,
                 source_uuid: Optional[str] = None, source_ts: Optional[str] = None,
                 source_cwd: Optional[str] = None) -> str:
    """STM 사본과 무손실 아카이브에 함께 기록한다.

    source_uuid/source_ts 는 상류(Claude Code transcript)가 주는 줄 고유 id 와
    실제 발화 시각이다. 아카이브는 이 둘이 있어야 재적재에도 중복이 안 생기고
    시간축이 맞는다. 상류가 못 주면(직접 호출 등) None 이고, 그때는 예전처럼
    적재 시각이 들어간다.

    source_cwd 는 그 턴이 실제로 일어난 디렉터리다. 체크포인트가 구간 전체를
    모아 프로젝트를 판정할 때 쓴다 — overlay 의 고정 workdir 을 쓰면 하루에
    여러 프로젝트를 오가도 전부 한 곳으로 기록된다.

    source_uuid 가 이미 messages 에 있으면(같은 transcript 줄의 재전송) 아무것도
    쓰지 않고 "duplicate" 를 돌려준다. 정상 저장은 "saved".
    """
    safe_content = sanitize(content, max_length=4000)
    conn = get_connection()
    with conn:
        open_row = conn.execute(
            "SELECT scope_key FROM sessions WHERE id=? AND ended_at IS NULL", (session_id,)
        ).fetchone()
        if not open_row:
            raise ValueError("session is not open")
        cur = conn.execute(
            "INSERT OR IGNORE INTO messages (session_id, role, content, source_cwd, source_uuid) VALUES (?,?,?,?,?)",
            (session_id, role, safe_content, str(source_cwd or ""), (source_uuid or None)),
        )
        inserted = bool(cur.rowcount)
    conn.close()
    if not inserted:
        return "duplicate"

    # 주입용 사본(messages)은 위에서 4000자로 잘렸다. 되짚기용 원문은 따로 남긴다.
    # 비밀값만 마스킹하고 길이는 건드리지 않는다 — 요약이 버린 디테일을 복구할
    # 유일한 경로라서, 여기서 또 자르면 계층을 나눈 의미가 없다.
    # 태그는 저장 위치를 바꾸지 않는다 — scope_key 는 위에서 읽은 세션 값 그대로다.
    # 나중에 "이 프로젝트 것만" 좁혀 보려고 붙이는 라벨일 뿐이다.
    archive_append_turn(
        session_id,
        role,
        redact_secrets(content or ""),
        scope_key=str(open_row["scope_key"] or ""),
        source_uuid=source_uuid,
        ts=_normalize_source_ts(source_ts),
        project_key=resolve_project_tag(source_cwd),
    )
    return "saved"


def _rec_field(rec: Dict[str, Any], *names: str) -> str:
    for n in names:
        v = rec.get(n)
        if v:
            return str(v)
    return ""


def save_messages_batch(records: List[Dict[str, Any]], scope_key: Optional[str] = None) -> Dict[str, int]:
    """transcript 레코드 여러 개를 한 번에 STM 과 아카이브에 적재한다.

    save_message 를 줄마다 부르면 줄마다 연결·트랜잭션·세션 확인이 생긴다. 여기서는
    native 세션 resolve 를 대화당 1회로 줄이고, engram.db 쓰기를 BEGIN IMMEDIATE 한
    트랜잭션 하나로, 아카이브 쓰기를 또 하나로 묶는다. 변환은 save_message 와 같다 —
    messages 는 sanitize(4000), 아카이브는 redact 만 한 원문(transcript_recovery 의
    live_message_text 와 일치해야 복구 비교가 어긋나지 않는다).

    레코드 키는 extract_turn_record 형태(role, text, uuid, timestamp, session_uuid, cwd)이며
    save 인자 이름(content, source_uuid, source_ts, source_cwd, native_session_id)도 받는다.

    반환: {"saved", "duplicate", "skipped_permanent"}.
      skipped_permanent — 세션을 정할 수 없거나 닫혀서 재resolve 후에도 못 쓰는 레코드.
        다시 시도해도 같은 결과라 호출자는 전진해도 된다.
    sqlite OperationalError(locked)·IO 오류·아카이브 실패는 예외로 올린다(일시 오류).
    messages 가 이미 커밋된 뒤 아카이브가 실패해도 재시도하면 messages 는 전부
    duplicate 이지만 아카이브는 source_uuid 가 있는 행을 전부 다시 INSERT OR IGNORE 하므로
    유실이 메워진다.
    """
    result = {"saved": 0, "duplicate": 0, "skipped_permanent": 0}
    if not records:
        return result
    scope = _normalize_scope_key(scope_key)

    # 1) 세션 resolve — 대화(native)별 1회. native 가 없는 레코드는 scope 최신 세션.
    def _native_of(rec: Dict[str, Any]) -> str:
        return _rec_field(rec, "native_session_id", "session_uuid").strip()

    session_for: Dict[str, Optional[int]] = {}

    def _resolve(native: str) -> Optional[int]:
        if native:
            sid = resolve_session_id_by_native(native, scope)
            if sid is not None:
                return sid
        return resolve_session_id_by_scope(scope)

    for rec in records:
        native = _native_of(rec)
        if native not in session_for:
            session_for[native] = _resolve(native)

    tag_cache: Dict[str, str] = {}

    def _tag(cwd: str) -> str:
        if cwd not in tag_cache:
            tag_cache[cwd] = resolve_project_tag(cwd or None)
        return tag_cache[cwd]

    # 2) engram.db 한 트랜잭션. 닫힌 세션을 만나면 롤백하고 해당 native 만 재resolve 해 1회 재시도.
    attempts = 2
    archive_rows: List[tuple] = []
    for attempt in range(attempts):
        result = {"saved": 0, "duplicate": 0, "skipped_permanent": 0}
        archive_rows = []
        closed_natives: "set[str]" = set()
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            open_scope: Dict[int, Optional[str]] = {}
            for rec in records:
                native = _native_of(rec)
                sid = session_for.get(native)
                if sid is None:
                    result["skipped_permanent"] += 1
                    continue
                if sid not in open_scope:
                    row = conn.execute(
                        "SELECT scope_key FROM sessions WHERE id=? AND ended_at IS NULL", (sid,)
                    ).fetchone()
                    open_scope[sid] = str(row["scope_key"] or "") if row else None
                if open_scope[sid] is None:
                    closed_natives.add(native)
                    continue
                role = str(rec.get("role") or "user")
                text = _rec_field(rec, "text", "content")
                source_uuid = _rec_field(rec, "uuid", "source_uuid") or None
                source_ts = _rec_field(rec, "timestamp", "source_ts") or None
                cwd = _rec_field(rec, "cwd", "source_cwd")
                cur = conn.execute(
                    "INSERT OR IGNORE INTO messages (session_id, role, content, source_cwd, source_uuid) VALUES (?,?,?,?,?)",
                    (sid, role, sanitize(text, max_length=4000), cwd, source_uuid),
                )
                inserted = bool(cur.rowcount)
                result["saved" if inserted else "duplicate"] += 1
                # 새로 저장된 행은 uuid 가 없어도 아카이브에 싣는다(save_message 와 같다).
                # 중복이어도 uuid 가 있으면 싣는다 — 앞선 시도에서 아카이브만 실패했을 수 있다.
                if (inserted or source_uuid) and text and text.strip():
                    archive_rows.append((
                        sid, role, redact_secrets(text), open_scope[sid], source_uuid,
                        _normalize_source_ts(source_ts), _tag(cwd),
                    ))
            if closed_natives and attempt + 1 < attempts:
                conn.execute("ROLLBACK")
            else:
                if closed_natives:
                    # 재resolve 후에도 닫혀 있다 — 영구 오류. 이 레코드들은 건너뛴다.
                    for rec in records:
                        if _native_of(rec) in closed_natives:
                            result["skipped_permanent"] += 1
                conn.execute("COMMIT")
                closed_natives = set()
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()
        if not closed_natives:
            break
        for native in closed_natives:
            session_for[native] = _resolve(native)

    # 3) 아카이브 한 트랜잭션. 실패는 예외 — 호출자가 재시도하면 위에서 설명한 대로 메워진다.
    if archive_rows:
        from core.storage.archive import _ensure_initialized, get_archive_connection

        _ensure_initialized(None)
        aconn = get_archive_connection(None)
        try:
            aconn.execute("BEGIN IMMEDIATE")
            try:
                for sid, role, text, scope_of_session, source_uuid, ts, ptag in archive_rows:
                    if ts:
                        aconn.execute(
                            "INSERT OR IGNORE INTO turns (session_id, scope_key, role, content, source_uuid, ts, project_key) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (sid, scope_of_session, role, text, source_uuid, ts, ptag),
                        )
                    else:
                        aconn.execute(
                            "INSERT OR IGNORE INTO turns (session_id, scope_key, role, content, source_uuid, project_key) "
                            "VALUES (?,?,?,?,?,?)",
                            (sid, scope_of_session, role, text, source_uuid, ptag),
                        )
                aconn.execute("COMMIT")
            except BaseException:
                try:
                    aconn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        finally:
            aconn.close()
    return result


def resolve_session_id_by_scope(scope_key: Optional[str]) -> Optional[int]:
    """스코프에 해당하는 가장 최근 세션 ID를 반환한다."""
    normalized = _normalize_scope_key(scope_key)
    conn = get_connection()
    row = conn.execute(
        "SELECT id FROM sessions WHERE scope_key = ? AND ended_at IS NULL ORDER BY started_at DESC, id DESC LIMIT 1",
        (normalized,),
    ).fetchone()
    conn.close()
    return int(row["id"]) if row else None


_NATIVE_SESSION_LOCK = threading.Lock()


def find_open_session_by_native(native_session_id: str) -> Optional[int]:
    """native id 를 가진 가장 최근 열린 세션 id. 조회 전용."""
    native = str(native_session_id or "").strip()
    if not native:
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id FROM sessions WHERE native_session_id = ? AND ended_at IS NULL "
            "ORDER BY started_at DESC, id DESC LIMIT 1",
            (native,),
        ).fetchone()
    finally:
        conn.close()
    return int(row["id"]) if row else None


def find_last_ended_session_by_native(native_session_id: str, scope_key: Optional[str] = None) -> Optional[int]:
    """같은 native id·scope 에서 가장 최근에 닫힌 세션 id (이어받을 부모). 없으면 None."""
    native = str(native_session_id or "").strip()
    if not native:
        return None
    normalized = _normalize_scope_key(scope_key)
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id FROM sessions WHERE native_session_id = ? AND scope_key = ? "
            "AND ended_at IS NOT NULL ORDER BY ended_at DESC, id DESC LIMIT 1",
            (native, normalized),
        ).fetchone()
    finally:
        conn.close()
    return int(row["id"]) if row else None


def link_continuation_by_native(session_id: int, native_session_id: str) -> Optional[int]:
    """새로 만든 세션의 continued_from 을, 같은 대화의 직전 종료 세션으로 채운다(비어 있을 때만).

    bootstrap 처럼 세션을 먼저 만들고 native id 를 나중에 아는 경로가 쓴다.
    반환: 연결된 부모 id 또는 None.
    """
    native = str(native_session_id or "").strip()
    if not native or not session_id:
        return None
    conn = get_connection()
    try:
        me = conn.execute(
            "SELECT scope_key, continued_from_session_id FROM sessions WHERE id=? AND ended_at IS NULL",
            (session_id,),
        ).fetchone()
        if not me or me["continued_from_session_id"] is not None:
            return None
        parent = conn.execute(
            "SELECT id FROM sessions WHERE native_session_id = ? AND scope_key = ? "
            "AND ended_at IS NOT NULL AND id <> ? ORDER BY ended_at DESC, id DESC LIMIT 1",
            (native, me["scope_key"], session_id),
        ).fetchone()
        if not parent:
            return None
        with conn:
            conn.execute(
                "UPDATE sessions SET continued_from_session_id=? WHERE id=? "
                "AND ended_at IS NULL AND continued_from_session_id IS NULL",
                (int(parent["id"]), session_id),
            )
        return int(parent["id"])
    finally:
        conn.close()


def close_idle_session(
    session_id: int, reason: str, ended_at: Optional[str] = None, cutoff: Optional[str] = None
) -> bool:
    """유휴/정리 종료. 요약·일일노트·reflection 없이 ended_at 과 close_reason 만 기록한다.

    close_session 과 분리된 이유: 수천 개를 한꺼번에 닫을 때 부작용(노트/LLM 호출)이 없어야 한다.
    이미 닫힌 세션이면 아무것도 바꾸지 않고 False.
    ended_at 은 'YYYY-MM-DD HH:MM:SS'(localtime) — 없으면 지금.
    cutoff('YYYY-MM-DD HH:MM:SS') 를 주면 같은 UPDATE 안에서 마지막 활동(MAX(messages.timestamp),
    없으면 started_at)이 cutoff 이하일 때만 닫는다 - 후보 조회와 UPDATE 사이에 메시지가 들어온
    세션을 닫지 않기 위해서다.
    """
    guard = ""
    params: list = []
    if cutoff:
        guard = (
            " AND COALESCE((SELECT MAX(timestamp) FROM messages WHERE session_id = sessions.id), "
            "sessions.started_at) <= ?"
        )
        params.append(str(cutoff))
    conn = get_connection()
    try:
        with conn:
            if ended_at:
                cur = conn.execute(
                    "UPDATE sessions SET ended_at=?, close_reason=? WHERE id=? AND ended_at IS NULL" + guard,
                    (str(ended_at), str(reason or ""), int(session_id), *params),
                )
            else:
                cur = conn.execute(
                    "UPDATE sessions SET ended_at=datetime('now','localtime'), close_reason=? "
                    "WHERE id=? AND ended_at IS NULL" + guard,
                    (str(reason or ""), int(session_id), *params),
                )
            return cur.rowcount == 1
    finally:
        conn.close()


def resolve_session_id_by_native(
    native_session_id: str,
    scope_key: Optional[str] = None,
    project_keys: Optional[List[str]] = None,
) -> Optional[int]:
    """LLM 대화(Claude/Codex sessionId) 하나에 engram 세션 하나를 물린다.

    이게 없으면 scope 안의 모든 대화가 세션 하나로 뭉친다 — 2026-09-18 실측에서
    LLM 세션 13개(session-agent-orchestration 13,007줄, ProjectIntelContunuum
    6,341줄, TruviewCADMOM 4,365줄 …)의 메시지가 engram 세션 654 하나에 들어갔고,
    그래서 체크포인트도 하나, 요약도 하나, 프로젝트도 뒤섞였다.

    열린 세션이 있으면 그걸 쓰고 없으면 만든다. 같은 대화가 동시에 두 번 들어와도
    세션이 갈리지 않도록 잠금 아래에서 확인한다.
    """
    native = str(native_session_id or "").strip()
    if not native:
        return None

    normalized = _normalize_scope_key(scope_key)
    with _NATIVE_SESSION_LOCK:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT id FROM sessions WHERE native_session_id = ? AND ended_at IS NULL "
                "ORDER BY started_at DESC, id DESC LIMIT 1",
                (native,),
            ).fetchone()
        finally:
            conn.close()
        if row:
            return int(row["id"])

        # 닫힌 같은 대화가 있으면 그 뒤를 잇는 새 세션이다. 되살리지(ended_at→NULL) 않는다.
        session_id = create_session(
            scope_key=normalized,
            project_keys=project_keys,
            continued_from_session_id=find_last_ended_session_by_native(native, normalized),
        )
        conn = get_connection()
        try:
            with conn:
                conn.execute(
                    "UPDATE sessions SET native_session_id=? WHERE id=?",
                    (native, session_id),
                )
        finally:
            conn.close()
        return session_id


def _format_memory(content: str, source: str, provider: str, project: str = "") -> str:
    """LTM 저장용 마크다운 포맷으로 변환.
    source: 'save' | 'close'
    이미 포맷이 적용된 내용이면 그대로 반환."""
    if content.startswith("---\nsource:"):
        return content
    date_str = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
    meta_parts = [f"source: {source}"]
    if provider:
        meta_parts.append(f"provider: {provider}")
    if project:
        meta_parts.append(f"project: {project}")
    header = "---\n" + "\n".join(meta_parts) + f"\ndate: {date_str}\n---\n\n"
    return header + content


def save_memory(
    session_id: Optional[int],
    content: str,
    keywords: Optional[str] = None,
    provider: str = "",
    model: str = "",
    source: str = "save",
    project: str = "",
):
    # sanitize 먼저(인젝션 방어), 이후 frontmatter 래핑 (--- 가 sanitize에서 ⟦---⟧ 로 깨지는 것 방지)
    safe_body = sanitize(content, max_length=2900)
    safe_content = _format_memory(safe_body, source, provider, project)
    if keywords is None:
        keywords = _extract_keywords(safe_content)

    conn = get_connection()
    with conn:
        # 1. memories 테이블 저장 (기존 필드 유지)
        cursor = conn.execute(
            "INSERT INTO memories (session_id, content, keywords, provider, model) VALUES (?,?,?,?,?)",
            (session_id, safe_content, keywords, provider, model),
        )
        episode_id = cursor.lastrowid

        # 2. 정규화된 키워드 테이블 저장
        if keywords.strip():
            # 쉼표나 공백으로 분리
            words = set()
            for part in keywords.replace(",", " ").split():
                w = part.strip().lower()
                if len(w) > 1:
                    words.add(w)

            for w in words:
                # 키워드 원본 저장 (중복 무시)
                conn.execute("INSERT OR IGNORE INTO keywords (name) VALUES (?)", (w,))
                row = conn.execute("SELECT id FROM keywords WHERE name = ?", (w,)).fetchone()
                if row:
                    kw_id = row["id"]
                    # 메모리-키워드 매핑 저장
                    conn.execute("INSERT OR IGNORE INTO memory_keywords (memory_id, keyword_id) VALUES (?, ?)", (episode_id, kw_id))
    conn.close()

    # EpisodeNode 비동기 임베딩 (ThreadPoolExecutor, bounded queue)
    _submit_embed_task(str(episode_id), safe_content, keywords, str(session_id or ""), provider, model)


def _async_upsert_episode(episode_id: str, content: str, keywords: str, session_id: str, provider: str = "", model: str = ""):
    """백그라운드 스레드(_embed_executor)에서 EpisodeNode 업서트를 시맨틱 워커 큐에 넣는다.

    Kuzu 는 워커만 연다. 워커가 준비 전이거나 큐가 가득 차면 조용히 건너뛴다 — 에피소드는
    SQLite 에 이미 저장됐고, 워커의 드리프트 스캔(missing_ids)이 나중에 채운다."""
    try:
        _semantic_client().upsert_episode_sync(
            episode_id=episode_id,
            content=content,
            keywords=keywords,
            session_id=session_id,
            created_at=datetime.now(tz=timezone.utc).isoformat(),
        )
    except Exception:
        pass


def _semantic_client():
    """Semantic worker client. A function so tests can substitute it."""
    # core.graph.semantic 패키지는 stm_promoter ↔ store 순환이 있어 지연 import 유지.
    from core.graph.semantic.client import get_semantic_client

    return get_semantic_client()


_FRONTMATTER_PROJECT_RE = re.compile(r"(?mi)^project:\s*(.+?)\s*$")
_FRONTMATTER_END_RE = re.compile(r"(?s)^---\s*\n.*?\n---\s*\n")
_PROJECT_DIGEST_RE = re.compile(r"-[0-9a-f]{8}$")
_RETRIEVAL_STOPWORDS = {
    "이",
    "가",
    "을",
    "를",
    "은",
    "는",
    "의",
    "에",
    "와",
    "과",
    "로",
    "한",
    "할",
}
_KOREAN_TOKEN_SUFFIXES = (
    "에서",
    "으로",
    "에게",
    "부터",
    "까지",
    "하는",
    "하며",
    "하고",
    "했다",
    "한",
    "을",
    "를",
    "은",
    "는",
    "이",
    "가",
    "의",
    "와",
    "과",
    "로",
)


def _episode_project(content: str) -> str:
    match = _FRONTMATTER_PROJECT_RE.search(content or "")
    return resolve_project_key(project_key=match.group(1)) if match else ""


def _portable_project_key(project_key: str) -> str:
    return _PROJECT_DIGEST_RE.sub("", resolve_project_key(project_key=project_key))


def _retrieval_tokens(text: str) -> set[str]:
    normalized = set()
    for token in _tokenize(text):
        if re.search(r"[가-힣]", token):
            for suffix in _KOREAN_TOKEN_SUFFIXES:
                if token.endswith(suffix) and len(token) - len(suffix) >= 2:
                    token = token[: -len(suffix)]
                    break
        if len(token) >= 2 and token not in _RETRIEVAL_STOPWORDS:
            normalized.add(token)
    return normalized


def _is_test_episode(content: str) -> bool:
    body = _FRONTMATTER_END_RE.sub("", content or "", count=1).strip()
    max_chars = int(get_cfg_value("memory.long_term.test_episode_max_chars", 120))
    if len(body) > max_chars:
        return False
    configured = get_cfg_value("memory.long_term.test_markers", ["테스트", "test", "verify", "placeholder"])
    markers = configured if isinstance(configured, list) else ["테스트", "test", "verify", "placeholder"]
    normalized = body.casefold()
    for marker in markers:
        normalized_marker = str(marker).strip().casefold()
        if not normalized_marker:
            continue
        if normalized_marker.isascii() and normalized_marker.isalnum():
            if re.search(rf"(?<![a-z0-9]){re.escape(normalized_marker)}(?![a-z0-9])", normalized):
                return True
        elif normalized_marker in normalized:
            return True
    return False


def _matches_declared_negative_control(content: str, query: str) -> bool:
    query_words = _retrieval_tokens(query)
    if not query_words:
        return False

    generic = {
        "다음",
        "작업",
        "새",
        "세션",
        "세션의",
        "직접",
        "패러프레이즈",
        "실행",
        "재측정",
        "무관",
        "질의",
        "질문",
    }
    for segment in re.split(r"[.\n]", content or ""):
        if "무관 질의" not in segment and "무관 질문" not in segment:
            continue
        declared_words = _retrieval_tokens(segment) - generic
        overlap = query_words & declared_words
        if len(overlap) >= 2 or any(len(word) >= 6 for word in overlap):
            return True
    return False


def _rank_episode_hits(
    hits: list[dict],
    project_key: str,
    limit: int,
    query: str = "",
    min_score: Optional[float] = None,
    raw_min_score: Optional[float] = None,
) -> list[dict]:
    normalized_project = resolve_project_key(project_key=project_key)
    portable_project = _portable_project_key(normalized_project)
    effective_min_score = (
        float(min_score)
        if min_score is not None
        else float(get_cfg_value("memory.long_term.min_score", 0.38))
    )
    effective_raw_min_score = (
        float(raw_min_score)
        if raw_min_score is not None
        else float(get_cfg_value("memory.long_term.raw_min_score", 0.47))
    )
    match_boost = float(get_cfg_value("memory.long_term.project_match_boost", 0.15))
    mismatch_penalty = float(get_cfg_value("memory.long_term.project_mismatch_penalty", 0.10))
    unknown_penalty = float(get_cfg_value("memory.long_term.unknown_project_penalty", 0.03))
    strict_project_scope = bool(get_cfg_value("memory.long_term.strict_project_scope", True))
    hangul_min_overlap = int(get_cfg_value("memory.long_term.hangul_min_token_overlap", 1))
    query_words = _retrieval_tokens(query)
    query_has_hangul = bool(re.search(r"[가-힣]", query or ""))

    ranked = []
    for hit in hits:
        content = str(hit.get("content", "") or "")
        if not content or _is_test_episode(content) or _matches_declared_negative_control(content, query):
            continue
        raw_score = float(hit.get("score", 0.0) or 0.0)
        if raw_score < effective_raw_min_score:
            continue
        episode_project = _episode_project(content)
        portable_episode_project = _portable_project_key(episode_project)
        if (
            strict_project_scope
            and portable_project
            and portable_episode_project
            and portable_episode_project != portable_project
        ):
            continue
        if query_has_hangul and query_words:
            content_words = _retrieval_tokens(_FRONTMATTER_END_RE.sub("", content, count=1))
            if len(query_words & content_words) < hangul_min_overlap:
                continue
        adjusted_score = raw_score
        if normalized_project:
            if portable_episode_project == portable_project:
                adjusted_score += match_boost
            elif episode_project:
                adjusted_score -= mismatch_penalty
            else:
                adjusted_score -= unknown_penalty
        if adjusted_score < effective_min_score:
            continue
        ranked.append(
            {
                **hit,
                "raw_score": round(raw_score, 4),
                "score": round(adjusted_score, 4),
                "project": episode_project,
            }
        )
    ranked.sort(key=lambda item: (item["score"], item["raw_score"]), reverse=True)
    return ranked[:limit]


async def search_memory_hits(
    query: str,
    limit: int = 5,
    max_age_days: int = 0,
    project_key: str = "",
    query_vec: Optional[list[float]] = None,
    min_score: Optional[float] = None,
    semantic_threshold: Optional[float] = None,
    semantic_graph: Any = None,
) -> list[dict]:
    """EpisodeNode 검색 결과를 오염 필터와 프로젝트 일치도로 재순위화한다.

    semantic_graph 를 주면 그 그래프(워커 프로세스 안, 또는 테스트)에서 직접 검색한다.
    주지 않으면 MCP 쪽이므로 워커에 위임하고, 워커가 준비 전이면 즉시 빈 목록을 돌려준다
    (호출부가 키워드 경로로 폴백한다)."""
    if query and semantic_graph is None:
        try:
            return await _semantic_client().search_memory_hits(
                query=query,
                limit=limit,
                max_age_days=max_age_days,
                project_key=project_key,
                query_vec=query_vec,
                min_score=min_score,
                semantic_threshold=semantic_threshold,
            )
        except Exception:
            return []
    if query:
        try:
            sg = semantic_graph
            if sg.enabled:
                configured_threshold = float(get_cfg_value("memory.long_term.semantic_threshold", 0.25))
                threshold = (
                    min(configured_threshold, float(semantic_threshold))
                    if semantic_threshold is not None
                    else configured_threshold
                )
                hits = await sg.episode_semantic_search(
                    query,
                    top_k=0,
                    threshold=threshold,
                    max_age_days=max_age_days,
                    query_vec=query_vec,
                )
                ranked = _rank_episode_hits(hits, project_key, limit, query=query, min_score=min_score)
                if ranked:
                    return ranked
        except Exception:
            pass
    return []


async def search_memories(
    query: str,
    limit: int = 5,
    max_age_days: int = 0,
    project_key: str = "",
    query_vec: Optional[list[float]] = None,
) -> List[str]:
    """EpisodeNode 시맨틱 검색 (SemanticGraph 활성 시 우선), 아니면 키워드 겹침 기반 fallback.

    Args:
        query: 검색어
        limit: 반환할 최대 결과 수
        max_age_days: 0이면 전체 기간, 양수면 최근 N일 이내만 검색
    """
    # 1. Semantic search via EpisodeNode (primary)
    if query:
        try:
            # core.graph.semantic 패키지는 stm_promoter ↔ store 순환이 있어 지연 import 유지.
            hits = await search_memory_hits(
                query,
                limit=limit,
                max_age_days=max_age_days,
                project_key=project_key,
                query_vec=query_vec,
            )
            if hits:
                return [h["content"] for h in hits]
        except Exception:
            pass

    # 2. Keyword fallback (SQLite)
    return search_memories_keyword(query, limit=limit, project_key=project_key)


def search_memories_keyword(query: str, limit: int = 5, project_key: str = "") -> List[str]:
    """SQLite 키워드 겹침 검색. 시맨틱 워커가 준비 전이거나 결과가 없을 때의 경로다."""
    query_words = _retrieval_tokens(query)
    conn = get_connection()
    rows = conn.execute("SELECT content, keywords FROM memories ORDER BY created_at DESC LIMIT 200").fetchall()
    conn.close()

    scored: list[dict] = []
    for row in rows:
        content = row["content"]
        if _is_test_episode(content):
            continue
        kw = _retrieval_tokens(row["keywords"] or "")
        content_words = _retrieval_tokens(content)
        overlap = len(query_words & (kw | content_words))
        if query_words and overlap <= 0:
            continue
        raw_score = overlap / max(1, len(query_words)) if query_words else 0.5
        scored.append({"id": "", "content": content, "score": raw_score, "created_at": ""})

    ranked = _rank_episode_hits(
        scored,
        project_key,
        limit,
        query=query,
        min_score=-1.0,
        raw_min_score=0.0,
    )
    return [hit["content"] for hit in ranked]


def get_recent_messages(session_id: int, limit: int = 20) -> List[dict]:
    conn = get_connection()
    rows = conn.execute(
        """SELECT role, content FROM messages
           WHERE session_id = ?
           ORDER BY timestamp ASC LIMIT ?""",
        (session_id, limit),
    ).fetchall()
    conn.close()
    return [{"role": r["role"], "content": r["content"]} for r in rows]


def get_recent_messages_by_scope(
    scope_key: Optional[str],
    limit: Optional[int] = None,
    within_minutes: Optional[int] = None,
) -> List[dict]:
    """스코프 내 최근 메시지를 세션 경계를 넘어 조회한다."""
    normalized_scope = _normalize_scope_key(scope_key)
    default_limit = int(get_cfg_value("memory.short_term.limit_turns", 8))
    default_window = int(get_cfg_value("memory.short_term.within_minutes", 120))
    safe_limit = max(1, min(limit if limit is not None else default_limit, 50))
    safe_window = max(1, min(within_minutes if within_minutes is not None else default_window, 60 * 24 * 7))

    conn = get_connection()
    rows = conn.execute(
        """SELECT m.role, m.content
           FROM messages m
           JOIN sessions s ON s.id = m.session_id
           WHERE s.scope_key = ?
             AND m.timestamp >= datetime('now','localtime', ?)
           ORDER BY m.timestamp DESC
           LIMIT ?""",
        (normalized_scope, f"-{safe_window} minutes", safe_limit),
    ).fetchall()
    conn.close()

    # 최신순으로 가져왔으므로 시간 오름차순으로 재정렬
    rows = list(reversed(rows))
    # context 주입 시 토큰 절약: 500자로 truncate (전문은 DB에 보존)
    return [{"role": r["role"], "content": r["content"][:500]} for r in rows]


def get_working_memory(scope_key: str) -> Dict[str, str]:
    """스코프의 임시 요약 메모리를 조회한다(만료 시 자동 무시)."""
    normalized_scope = _normalize_scope_key(scope_key)
    conn = get_connection()
    row = conn.execute(
        """SELECT summary, open_intents, updated_at, expires_at
           FROM working_memory
           WHERE scope_key = ?
             AND (expires_at IS NULL OR expires_at > datetime('now','localtime'))""",
        (normalized_scope,),
    ).fetchone()
    conn.close()
    if not row:
        return {}
    return {
        "summary": row["summary"] or "",
        "open_intents": row["open_intents"] or "",
        "updated_at": row["updated_at"] or "",
        "expires_at": row["expires_at"] or "",
    }


def upsert_working_memory(
    scope_key: Optional[str],
    summary: str,
    open_intents: str = "",
    ttl_hours: Optional[int] = None,
):
    """임시 메모리를 upsert하며 만료시간을 갱신한다."""
    normalized_scope = _normalize_scope_key(scope_key)
    summary_max = int(get_cfg_value("memory.working.store_summary_max_chars", 1200))
    intents_max = int(get_cfg_value("memory.working.store_open_intents_max_chars", 600))
    default_ttl = int(get_cfg_value("memory.working.ttl_hours", 48))

    safe_summary = sanitize(summary, max_length=summary_max)
    safe_open_intents = sanitize(open_intents, max_length=intents_max)
    ttl_value = ttl_hours if ttl_hours is not None else default_ttl
    # ttl_hours=0 → expires_at=NULL (무기한 보존). 그 외: 1~720시간 클램핑.
    permanent = ttl_value == 0

    conn = get_connection()
    with conn:
        if permanent:
            conn.execute(
                """INSERT INTO working_memory (scope_key, summary, open_intents, updated_at, expires_at)
                   VALUES (?, ?, ?, datetime('now','localtime'), NULL)
                   ON CONFLICT(scope_key) DO UPDATE SET
                     summary = excluded.summary,
                     open_intents = excluded.open_intents,
                     updated_at = datetime('now','localtime'),
                     expires_at = NULL""",
                (normalized_scope, safe_summary, safe_open_intents),
            )
        else:
            safe_ttl = max(1, min(ttl_value, 24 * 30))
            conn.execute(
                """INSERT INTO working_memory (scope_key, summary, open_intents, updated_at, expires_at)
                   VALUES (?, ?, ?, datetime('now','localtime'), datetime('now','localtime', ?))
                   ON CONFLICT(scope_key) DO UPDATE SET
                     summary = excluded.summary,
                     open_intents = excluded.open_intents,
                     updated_at = datetime('now','localtime'),
                     expires_at = excluded.expires_at""",
                (normalized_scope, safe_summary, safe_open_intents, f"+{safe_ttl} hours"),
            )
        conn.execute("DELETE FROM working_memory WHERE expires_at IS NOT NULL AND expires_at <= datetime('now','localtime')")
    conn.close()


def append_working_memory_hint(
    scope_key: Optional[str],
    user_content: str,
    assistant_content: str,
    ttl_hours: Optional[int] = None,
    max_length: Optional[int] = None,
):
    """최근 턴을 임시 메모리 요약 문자열에 누적한다."""
    default_ttl = int(get_cfg_value("memory.working.ttl_hours", 48))
    default_max_length = int(get_cfg_value("memory.working.max_compact_length", 900))
    user_clip = int(get_cfg_value("memory.working.user_clip_chars", 120))
    assistant_clip = int(get_cfg_value("memory.working.assistant_clip_chars", 160))

    ttl_value = ttl_hours if ttl_hours is not None else default_ttl
    max_length_value = max_length if max_length is not None else default_max_length

    current = get_working_memory(scope_key)
    existing = current.get("summary", "")

    turn = f"U:{_clip(user_content, user_clip)} | A:{_clip(assistant_content, assistant_clip)}"
    merged = turn if not existing else f"{existing} || {turn}"
    if len(merged) > max_length_value:
        merged = merged[-max_length_value:]

    upsert_working_memory(scope_key, merged, open_intents=current.get("open_intents", ""), ttl_hours=ttl_value)


def list_memories(limit: int = 20) -> List[str]:
    conn = get_connection()
    rows = conn.execute("SELECT content, created_at FROM memories ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    results: List[str] = []
    for r in rows:
        content = r["content"] or ""
        created_at = r["created_at"] or ""

        # frontmatter 블록은 문서 최상단에 있어야 하므로 조회 시 prefix를 붙이지 않는다.
        if content.lstrip().startswith("---"):
            results.append(content)
        else:
            results.append(f"[{created_at}] {content}" if created_at else content)
    return results


def _extract_keywords(text: str) -> str:
    words = _tokenize(text)
    # 2글자 이상, 불용어 제외
    stop = {"이", "그", "저", "것", "수", "등", "및", "는", "을", "를", "이다", "있다"}
    return " ".join(w for w in set(words) if len(w) >= 2 and w not in stop)


def _tokenize(text: str) -> List[str]:
    return re.findall(r"[가-힣a-zA-Z0-9]+", (text or "").lower())


def _normalize_scope_key(scope_key: Optional[str]) -> str:
    key = (scope_key or "").strip()
    if key:
        return key
    return str(get_cfg_value("memory.scope.default_fallback", get_default_fallback_scope_key()))


def _clip(text: str, limit: int) -> str:
    cleaned = sanitize(text or "", max_length=limit)
    return cleaned

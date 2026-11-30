"""STM → LTM 승격 파이프라인.

overlay 세션 종료 시 scope='overlay' 최근 대화를 Claude Code로 요약 → memories 저장.

신호 3개 weighted sum (합계 1.0):
  novelty  (0.25): 기존 기억과 얼마나 다른가  — fuzzy triangular membership
  activity (0.30): 대화량 (user 턴 수 기반)
  recency  (0.45): 마지막 승격 이후 경과 시간

score >= 0.5 이면 Claude Code 단발 요약 → save_memory()
"""

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from core.storage.db import get_connection
from core.memory.store import save_memory, upsert_working_memory
from core.context.project_scope import resolve_kg_node_id, resolve_project_key
from core.memory.daily_checkpoint import append_daily_checkpoint
from core.observability.activity import log_activity
from core.graph.knowledge import get_kg
from .client import SemanticNotReady, SemanticOpError, get_semantic_client
from core.memory.scope import CONTINUUM_SCOPE

logger = logging.getLogger(__name__)

_PROMOTE_TS_FILE = Path.home() / ".engram" / "_stm_promote_ts.json"
_AUTO_CHECKPOINT_STATE_FILE = Path.home() / ".engram" / "_auto_checkpoint_state.json"
_AUTO_CHECKPOINT_LOCK = threading.Lock()
_CHECKPOINT_LOCKS: dict[int, threading.Lock] = {}
_CHECKPOINT_LOCKS_GUARD = threading.Lock()
_CHECKPOINT_LEASE_SECONDS = 300.0
_CHECKPOINT_CLAIM_LOCAL = threading.local()


def _checkpoint_lock(session_id: int) -> threading.Lock:
    """Serialize one session's watermark read/side-effects/write in-process."""
    with _CHECKPOINT_LOCKS_GUARD:
        return _CHECKPOINT_LOCKS.setdefault(session_id, threading.Lock())


def _claim_checkpoint(session_id: int, last_message_id: int) -> tuple[str, str]:
    """Atomically claim a watermark across broker/direct SQLite processes."""
    claim_id, now = uuid.uuid4().hex, time.time()
    conn = get_connection()
    try:
        with conn:
            inserted = conn.execute(
                "INSERT OR IGNORE INTO session_checkpoint_claims(session_id,last_message_id,claim_id,status,claimed_at) VALUES(?,?,?,'processing',?)",
                (session_id, last_message_id, claim_id, now),
            ).rowcount
            if inserted:
                _CHECKPOINT_CLAIM_LOCAL.value = (session_id, last_message_id, claim_id)
                return "acquired", claim_id
            row = conn.execute(
                "SELECT claim_id,status,claimed_at FROM session_checkpoint_claims WHERE session_id=? AND last_message_id=?",
                (session_id, last_message_id),
            ).fetchone()
            if not row or row["status"] == "completed":
                return "completed", ""
            if row["status"] == "failed" or float(row["claimed_at"] or 0) < now - _CHECKPOINT_LEASE_SECONDS:
                replaced = conn.execute(
                    "UPDATE session_checkpoint_claims SET claim_id=?,status='processing',claimed_at=? WHERE session_id=? AND last_message_id=? AND claim_id=? AND status=?",
                    (claim_id, now, session_id, last_message_id, row["claim_id"], row["status"]),
                ).rowcount
                if replaced:
                    _CHECKPOINT_CLAIM_LOCAL.value = (session_id, last_message_id, claim_id)
                    return "acquired", claim_id
            return "busy", ""
    finally:
        conn.close()


def _finish_checkpoint_claim(session_id: int, last_message_id: int, claim_id: str, status: str) -> None:
    conn = get_connection()
    try:
        with conn:
            conn.execute(
                "UPDATE session_checkpoint_claims SET status=?,claimed_at=? WHERE session_id=? AND last_message_id=? AND claim_id=?",
                (status, time.time(), session_id, last_message_id, claim_id),
            )
    finally:
        conn.close()
        if getattr(_CHECKPOINT_CLAIM_LOCAL, "value", None) == (session_id, last_message_id, claim_id):
            _CHECKPOINT_CLAIM_LOCAL.value = None


def checkpoint_open_session(
    session_id: int,
    scope_key: str,
    summary: str,
    open_intents: str = "",
    *,
    progress: str = "",
    cwd: str = "",
    external_daily_dir: str = "",
    source: str = "explicit",
) -> dict:
    """Commit one non-terminal STM checkpoint through the shared coordinator.

    The database watermark, rather than a process-local file, makes retries and
    broker restarts idempotent.  This function intentionally never reflects or
    changes ``sessions.ended_at``.
    """
    with _checkpoint_lock(session_id):
        try:
            return _checkpoint_open_session_locked(
                session_id, scope_key, summary, open_intents, progress=progress,
                cwd=cwd, external_daily_dir=external_daily_dir, source=source,
            )
        except Exception:
            active = getattr(_CHECKPOINT_CLAIM_LOCAL, "value", None)
            if active and active[0] == session_id:
                _finish_checkpoint_claim(*active, "failed")
            raise


# cwd 가 붙은 메시지가 이 비율에 못 미치면 구간을 대표한다고 보지 않는다.
# source_cwd 는 2026-09-17 에 도입돼서, 그 전 메시지는 전부 비어 있다. 한 구간에
# 옛 메시지 1,497건과 새 메시지 119건이 섞였을 때 뒤의 119건만으로 프로젝트를
# 판정했더니, 다른 창에서 하던 작업이 이 구간 전체의 프로젝트가 됐다.
_CWD_COVERAGE_FLOOR = 0.5


def _observed_project_keys(rows) -> list[str]:
    """체크포인트 구간의 메시지에 붙은 cwd 에서 프로젝트 키를 뽑는다.

    많이 등장한 순으로 돌려준다. cwd 를 가진 메시지가 구간의 과반이 안 되면
    빈 목록 — 표본이 구간을 대표하지 못한다. 그때는 호출부가 예전처럼 인자
    cwd(overlay workdir)로 떨어진다. 틀린 판정보다 판정 보류가 낫다.
    """
    counts: dict[str, int] = {}
    total = 0
    tagged = 0
    for row in rows:
        total += 1
        try:
            raw = row["source_cwd"]
        except (KeyError, IndexError):
            return []
        if not raw:
            continue
        tagged += 1
        key = resolve_project_key(cwd=str(raw))
        if key:
            counts[key] = counts.get(key, 0) + 1

    if not total or tagged / total < _CWD_COVERAGE_FLOOR:
        return []
    return sorted(counts, key=lambda k: -counts[k])


def _checkpoint_open_session_locked(
    session_id: int, scope_key: str, summary: str, open_intents: str = "", *,
    progress: str = "", cwd: str = "", external_daily_dir: str = "", source: str = "explicit",
) -> dict:
    conn = get_connection()
    try:
        session = conn.execute(
            "SELECT id FROM sessions WHERE id=? AND scope_key=? AND ended_at IS NULL",
            (session_id, scope_key),
        ).fetchone()
        if not session:
            return {"status": "no_open_session"}
        checkpoint = conn.execute(
            "SELECT last_message_id FROM session_checkpoints WHERE session_id=?", (session_id,)
        ).fetchone()
        watermark = int(checkpoint["last_message_id"] if checkpoint else 0)
        # source_cwd 는 나중에 붙은 컬럼이라, 마이그레이션 전 DB 에도 뜨도록
        # 열을 명시하지 않는다. 부재는 _observed_project_keys 가 흡수한다.
        rows = conn.execute(
            "SELECT * FROM messages WHERE session_id=? AND id>? ORDER BY id",
            (session_id, watermark),
        ).fetchall()
        if not rows or not any(row["role"] in {"user", "assistant"} for row in rows):
            return {"status": "no_new_messages", "session_id": session_id}
        last_message_id = int(rows[-1]["id"])
    finally:
        conn.close()

    claim_state, claim_id = _claim_checkpoint(session_id, last_message_id)
    if claim_state == "completed":
        return {"status": "no_new_messages", "session_id": session_id}
    if claim_state != "acquired":
        return {"status": "busy", "session_id": session_id}

    # 이 구간이 실제로 어느 프로젝트에서 일어났는지는 메시지에 붙은 cwd 가 안다.
    # 인자로 온 cwd 는 overlay 의 고정 workdir 이라, 하루에 여러 프로젝트를 오가도
    # 늘 같은 값이다(2026-09-17 실측: 30분 버킷 56개 중 35개가 2개 이상 섞임).
    observed_keys = _observed_project_keys(rows)
    project_keys = observed_keys or ([resolve_project_key(cwd=cwd)] if cwd else [])
    project_keys = [k for k in project_keys if k]
    project_key = project_keys[0] if project_keys else ""

    # 구간에 프로젝트가 하나일 때만 그 노트의 Progress 를 갱신한다. 섞인 구간의
    # 요약은 여러 프로젝트 이야기가 한 문장에 엉켜 있어서, 그걸 각 노트에 복사하면
    # 문서마다 남의 작업이 실린다. 프로젝트별 요약 분리는 후속 과제다.
    project_node_id = resolve_kg_node_id(project_key) if len(project_keys) == 1 else None
    if project_node_id:
        try:
            kg = get_kg()
            if kg.update_node_progress(project_node_id, summary=summary, progress=progress, open_intents=open_intents):
                node = kg.get_node(project_node_id)
                if node:
                    try:
                        # 워커 큐에 넣는다. 준비 전이면 건너뛴다 — 그래프는 SQLite 의 파생물이라
                        # 워커의 content_hash 스캔이 나중에 채운다.
                        get_semantic_client().upsert_node_sync(
                            node_id=node["id"], title=node["title"], node_type=node["type"],
                            tags=node.get("tags", []), summary=node["summary"], force_reembed=True,
                        )
                    except (SemanticNotReady, SemanticOpError) as exc:
                        logger.info("checkpoint KG re-embed deferred: %s", exc)
        except Exception:
            logger.exception("checkpoint KG progress update failed: session=%s", session_id)
    upsert_working_memory(scope_key, summary, open_intents=open_intents)
    promoted = maybe_promote(
        scope_key, summary_override=summary, project=project_key,
        session_id=session_id, after_message_id=watermark,
        source="auto-checkpoint" if source == "automatic" else "save",
    )
    checkpoint_id = f"{scope_key}-{session_id}-{last_message_id}"
    note_result = append_daily_checkpoint(
        checkpoint_id=checkpoint_id, now=datetime.now().astimezone(), summary=summary,
        open_intents=open_intents, project_key=project_key, project_node_id=project_node_id,
        project_keys=project_keys,
        external_daily_dir=external_daily_dir,
        journal_transcript=[dict(row) for row in rows] if source == "automatic" else None,
    )
    conn = get_connection()
    try:
        with conn:
            # 요약을 만드는 동안 복구 도구가 메시지 id 를 다시 매겼을 수 있다. 그때
            # last_message_id 는 이 세션에 없거나 다른 행을 가리킨다 — 낡은 워터마크를
            # 기록하면 새 행들이 영구히 체크포인트에서 빠지거나 중복 요약된다.
            still_there = conn.execute(
                "SELECT 1 FROM messages WHERE id=? AND session_id=?", (last_message_id, session_id)
            ).fetchone()
            if not still_there:
                stale = True
            else:
                stale = False
                # 워터마크는 단조 증가일 때만 갱신한다.
                conn.execute(
                    "INSERT INTO session_checkpoints(session_id,last_message_id,checkpoint_id,updated_at) VALUES(?,?,?,datetime('now','localtime')) "
                    "ON CONFLICT(session_id) DO UPDATE SET last_message_id=excluded.last_message_id, checkpoint_id=excluded.checkpoint_id, updated_at=excluded.updated_at "
                    "WHERE excluded.last_message_id > session_checkpoints.last_message_id",
                    (session_id, last_message_id, checkpoint_id),
                )
    finally:
        conn.close()
    if stale:
        _finish_checkpoint_claim(session_id, last_message_id, claim_id, "failed")
        logger.warning("checkpoint watermark stale (messages renumbered): session=%s", session_id)
        return {"status": "stale", "session_id": session_id}
    _finish_checkpoint_claim(session_id, last_message_id, claim_id, "completed")
    log_activity(actor="auto-checkpoint" if source == "automatic" else "session-summary", project=project_key,
                 action=summary, detail=f"checkpoint={checkpoint_id}; ltm_promoted={promoted}")
    return {"status": "checkpointed", "session_id": session_id, "checkpoint_id": checkpoint_id,
        "ltm_promoted": promoted, **note_result}


# ── Triangular membership + COG defuzz ─────────────────────────────────────


def _trimf(x: float, a: float, b: float, c: float) -> float:
    if x <= a or x >= c:
        return 0.0
    if x <= b:
        return (x - a) / (b - a)
    return (c - x) / (c - b)


def _novelty_membership(cosine_dist: float) -> float:
    """코사인 거리(0~1) → fuzzy novelty score(0~1), COG defuzz."""
    low = max(0.0, 1.0 - cosine_dist / 0.35)
    medium = _trimf(cosine_dist, 0.2, 0.5, 0.8)
    high = max(0.0, (cosine_dist - 0.5) / 0.5)
    total = low + medium + high
    if total < 1e-9:
        return 0.5
    return (0.1 * low + 0.5 * medium + 0.9 * high) / total


# ── Promotion state ─────────────────────────────────────────────────────────


def _get_last_promoted_ts(scope_key: str) -> Optional[str]:
    try:
        data = json.loads(_PROMOTE_TS_FILE.read_text())
        return data.get(scope_key)
    except Exception:
        return None


def _set_last_promoted_ts(scope_key: str) -> None:
    try:
        data: dict = {}
        try:
            data = json.loads(_PROMOTE_TS_FILE.read_text())
        except Exception:
            pass
        # sqlite의 datetime('now','localtime') 포맷과 맞춘다 — ISO 'T' 구분자로
        # 저장하면 m.timestamp > last_ts 문자열 비교가 같은 날 메시지를 전부
        # 걸러버린다(' ' < 'T'). fromisoformat은 공백 구분자도 파싱한다.
        data[scope_key] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        tmp = _PROMOTE_TS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, _PROMOTE_TS_FILE)
    except Exception as e:
        logger.warning("promote ts 저장 실패: %s", e)


# ── Message retrieval ────────────────────────────────────────────────────────


def _get_promotable_messages(scope_key: str, max_minutes: int = 240, session_id: int | None = None, after_message_id: int = 0) -> list[dict]:
    """마지막 승격 이후 + max_minutes 범위 내 메시지만 반환 (중복 방지)."""
    if session_id is not None:
        conn = get_connection()
        try:
            rows = conn.execute(
                "SELECT role, content FROM messages WHERE session_id=? AND id>? ORDER BY id LIMIT 100",
                (session_id, after_message_id),
            ).fetchall()
        finally:
            conn.close()
        return [{"role": r["role"], "content": r["content"]} for r in rows]
    last_ts = _get_last_promoted_ts(scope_key)
    conn = get_connection()
    try:
        if last_ts:
            rows = conn.execute(
                """SELECT m.role, m.content
                   FROM messages m JOIN sessions s ON s.id = m.session_id
                   WHERE s.scope_key = ?
                     AND m.timestamp > ?
                     AND m.timestamp >= datetime('now','localtime', ?)
                   ORDER BY m.timestamp ASC LIMIT 100""",
                (scope_key, last_ts, f"-{max_minutes} minutes"),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT m.role, m.content
                   FROM messages m JOIN sessions s ON s.id = m.session_id
                   WHERE s.scope_key = ?
                     AND m.timestamp >= datetime('now','localtime', ?)
                   ORDER BY m.timestamp ASC LIMIT 100""",
                (scope_key, f"-{max_minutes} minutes"),
            ).fetchall()
    finally:
        conn.close()
    return [{"role": r["role"], "content": r["content"]} for r in rows]


# ── Signal computation ───────────────────────────────────────────────────────


def _compute_novelty(msgs: list[dict]) -> float:
    """대화 centroid와 기존 기억 유사도 기반 novelty (0=기존과 유사, 1=새로움).

    호출부(maybe_promote)는 이벤트 루프 없는 스레드(overlay 메인 tkinter 스레드 등)라
    워커의 동기 클라이언트로 부른다. overlay 처럼 워커 감독이 없는 프로세스는 곧바로
    NotReady 가 되어 중립값(0.5)으로 떨어진다(예전의 overlay 역할 비활성과 같다)."""
    try:
        text = " ".join(m["content"][:150] for m in msgs[-8:])
        distance = get_semantic_client().episode_novelty_sync(text).get("distance")
        if distance is not None:
            return _novelty_membership(float(distance))
    except Exception as e:
        logger.debug("novelty 계산 실패 (중립 0.5 사용): %s", e)
    return 0.5


def _compute_activity(msgs: list[dict]) -> float:
    """user 턴 수 기반 활동량 (8턴이면 1.0)."""
    user_turns = sum(1 for m in msgs if m["role"] == "user")
    return min(user_turns / 8.0, 1.0)


def _compute_recency(scope_key: str) -> float:
    """마지막 승격 이후 경과 시간 (6시간이면 1.0, 처음이면 1.0)."""
    last_ts = _get_last_promoted_ts(scope_key)
    if not last_ts:
        return 1.0
    try:
        hours = (datetime.now() - datetime.fromisoformat(last_ts)).total_seconds() / 3600
        return min(hours / 6.0, 1.0)
    except Exception:
        return 1.0


def _compute_score(novelty: float, activity: float, recency: float) -> float:
    return novelty * 0.25 + activity * 0.30 + recency * 0.45


# ── Claude Code summary ──────────────────────────────────────────────────────


def _call_claude_once(prompt: str, timeout: float) -> Optional[str]:
    """기존 Claude Code OAuth 인증을 사용하는 안전 모드 단발 호출."""
    from core.identity.reflection_client import call_claude_resumable

    text, _session_id = call_claude_resumable(prompt, timeout=timeout)
    return text.strip() if text and text.strip() else None


def _summarize_with_claude(msgs: list[dict]) -> Optional[str]:
    lines = []
    for m in msgs[-12:]:
        role = "사용자" if m["role"] == "user" else "AI"
        lines.append(f"{role}: {m['content'][:200]}")
    prompt = (
        "다음 대화에서 기억할 핵심 정보만 1~2문장으로 정리해줘. "
        "결정사항, 중요한 사실, 새로 알게 된 내용 위주로.\n\n" + "\n".join(lines) + "\n\n요약:"
    )
    return _call_claude_once(prompt, timeout=60.0)


# ── Working memory (세션 종료 시 항상 갱신 — novelty/score 게이팅 없음) ────


_WM_MAX_MESSAGES = 40


def _get_recent_messages_for_scope(scope_key: str, limit: int = _WM_MAX_MESSAGES) -> list[dict]:
    """스코프의 가장 최근 세션(방금 끝난 세션)에서 최근 메시지를 가져온다."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """SELECT m.role, m.content
               FROM messages m
               JOIN sessions s ON s.id = m.session_id
               WHERE s.scope_key = ?
               ORDER BY m.timestamp DESC LIMIT ?""",
            (scope_key, limit),
        ).fetchall()
    finally:
        conn.close()
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def _summarize_working_memory_with_claude(msgs: list[dict]) -> Optional[dict]:
    """세션 요약 + 다음 작업(open_intents)을 Claude Code 단발 호출로 생성한다."""
    lines = []
    for m in msgs:
        role = "사용자" if m["role"] == "user" else "AI"
        lines.append(f"{role}: {m['content'][:300]}")
    prompt = (
        "다음은 방금 끝난 대화 세션이다. 정확히 두 줄로만 답해라.\n"
        "1번째 줄: '요약: ' 뒤에 이번 세션에서 한 일을 1~2문장으로.\n"
        "2번째 줄: '다음 작업: ' 뒤에 아직 안 끝난 일이 있으면 적고, 없으면 '없음'.\n\n"
        + "\n".join(lines)
        + "\n\n답변:"
    )
    text = _call_claude_once(prompt, timeout=60.0)
    if not text:
        return None

    summary = ""
    open_intents = ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("요약:"):
            summary = line[len("요약:"):].strip()
        elif line.startswith("다음 작업:"):
            val = line[len("다음 작업:"):].strip()
            open_intents = "" if val in ("없음", "-", "") else val
    if not summary:
        # 파싱 실패 시 원문 전체를 summary로 (완전히 버리는 것보단 나음)
        summary = text[:500]
    return {"summary": summary, "open_intents": open_intents}


def update_working_memory_from_recent_session(scope_key: str = CONTINUUM_SCOPE) -> bool:
    """세션 종료 시 항상 실행 — Claude Code로 요약해 working_memory를 갱신한다."""
    msgs = _get_recent_messages_for_scope(scope_key)
    if not msgs:
        logger.debug("working_memory update skip: 메시지 없음 (scope=%s)", scope_key)
        return False

    result = _summarize_working_memory_with_claude(msgs)
    if not result:
        return False

    upsert_working_memory(scope_key, result["summary"], open_intents=result["open_intents"])
    logger.info("working_memory 갱신 완료 (scope=%s): %s", scope_key, result["summary"][:80])
    return True


def update_working_memory_from_recent_session_async(scope_key: str = CONTINUUM_SCOPE) -> threading.Thread:
    t = threading.Thread(target=update_working_memory_from_recent_session, args=(scope_key,), daemon=True)
    t.start()
    return t


# ── Main entry point ─────────────────────────────────────────────────────────


def maybe_promote(
    scope_key: str = CONTINUUM_SCOPE,
    *,
    summary_override: str = "",
    project: str = "",
    session_id: int | None = None,
    after_message_id: int = 0,
    source: str = "save",
) -> bool:
    """STM → LTM 승격 시도. 승격 발생 시 True 반환."""
    msgs = _get_promotable_messages(scope_key, session_id=session_id, after_message_id=after_message_id)
    if not msgs:
        logger.debug("promote skip: 새 메시지 없음 (scope=%s)", scope_key)
        return False

    novelty = _compute_novelty(msgs)
    activity = _compute_activity(msgs)
    recency = _compute_recency(scope_key)
    score = _compute_score(novelty, activity, recency)

    logger.info(
        "promote score=%.2f (novelty=%.2f act=%.2f rec=%.2f) msgs=%d scope=%s",
        score,
        novelty,
        activity,
        recency,
        len(msgs),
        scope_key,
    )

    if score < 0.5:
        logger.debug("promote skip: score=%.2f < 0.5", score)
        return False

    summary = summary_override.strip() or _summarize_with_claude(msgs)
    if not summary:
        return False

    save_memory(
        session_id,
        f"[overlay] {summary}",
        source=source,
        project=project,
    )
    _set_last_promoted_ts(scope_key)
    logger.info("STM→LTM 승격 완료 (score=%.2f): %s", score, summary[:80])
    return True


def _load_auto_checkpoint_state() -> dict:
    try:
        data = json.loads(_AUTO_CHECKPOINT_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_auto_checkpoint_state(data: dict) -> None:
    _AUTO_CHECKPOINT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _AUTO_CHECKPOINT_STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, _AUTO_CHECKPOINT_STATE_FILE)


# 이 시간을 넘게 조용한 세션은 마감 대상으로 보지 않는다. 사람이 떠난 지
# 오래라 지금 요약해봐야 맥락이 없고, 닫히지 않는 세션이 쌓여 있어서 상한이
# 없으면 폴링마다 과거가 밀려 나온다.
_STALE_SESSION_SECONDS = 6 * 3600


def _get_auto_checkpoint_candidates(
    scope_key: str,
    *,
    idle_seconds: int,
    min_user_turns: int,
    stale_seconds: int = _STALE_SESSION_SECONDS,
) -> list[dict]:
    """마감할 만한 열린 세션을 돌려준다(갓 잠잠해진 것부터).

    예전에는 scope 안 최신 세션 하나만 후보였고, 세션이 LLM 대화마다 갈리면
    나머지가 영원히 마감을 못 받는다 — 2026-09-17 하루에만 423개 메시지가
    그렇게 묻혔다.

    다만 상한도 필요하다. 세션은 binding 없이는 닫히지 않아 몇 주씩 열려 있고
    (2026-09-18 기준 254개), 그런 세션은 "유휴 30분"을 언제나 만족한다. 상한이
    없으면 폴링마다 묵은 세션이 쏟아진다 — 실제로 1분 간격으로 9월 6일·7일·
    12일자 세션의 체크포인트가 연달아 적혔다.

    상한은 평가 *전에* SQL 에서 건다. 평가 뒤에 거르면 처리량만 줄고 훑는
    비용은 그대로다 — 2026-11-20 실측, 열린 세션 5,046개(최근 하루 활성 18개)를
    60초마다 세션당 연결 하나씩 열어 평가하느라 overlay 호스트가 코어 하나와
    초당 5~8MB 읽기를 상시 점유했다.
    """
    now = datetime.now()
    # messages.timestamp 는 datetime('now','localtime') 형식(YYYY-MM-DD HH:MM:SS)이라
    # 같은 형식 문자열끼리 비교하면 시각 비교가 된다. 정밀 판정은 아래 평가가 다시 한다.
    newest_allowed = (now - timedelta(seconds=idle_seconds)).strftime("%Y-%m-%d %H:%M:%S")
    oldest_allowed = (now - timedelta(seconds=stale_seconds)).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_connection()
    try:
        sessions = conn.execute(
            """SELECT id FROM (
                   SELECT s.id AS id, s.started_at AS started_at,
                          (SELECT MAX(m.timestamp) FROM messages m
                            WHERE m.session_id = s.id) AS last_ts
                     FROM sessions s
                    WHERE s.scope_key = ? AND s.ended_at IS NULL
               )
               WHERE last_ts IS NOT NULL AND last_ts >= ? AND last_ts <= ?
               ORDER BY started_at DESC""",
            (scope_key, oldest_allowed, newest_allowed),
        ).fetchall()

        found = []
        for session in sessions:
            candidate = _evaluate_checkpoint_candidate(
                int(session["id"]),
                idle_seconds=idle_seconds,
                min_user_turns=min_user_turns,
                conn=conn,
            )
            if candidate and candidate["idle_for"] <= stale_seconds:
                found.append(candidate)
    finally:
        conn.close()
    # 갓 잠잠해진 세션부터 처리한다. 오래된 쪽을 앞세우면 몇 주 묵은 세션이
    # 줄을 서서, 지금 막 끝난 대화가 계속 뒤로 밀린다.
    return sorted(found, key=lambda c: c["idle_for"])


def _evaluate_checkpoint_candidate(
    session_id: int,
    *,
    idle_seconds: int,
    min_user_turns: int,
    conn=None,
) -> dict | None:
    own_conn = conn is None
    if own_conn:
        conn = get_connection()
    try:
        checkpoint = conn.execute(
            "SELECT last_message_id FROM session_checkpoints WHERE session_id=?", (session_id,)
        ).fetchone()
        last_message_id = int(checkpoint["last_message_id"] if checkpoint else 0)
        rows = conn.execute(
            """SELECT id, role, content, timestamp
               FROM messages
               WHERE session_id = ? AND id > ?
               ORDER BY id DESC LIMIT 200""",
            (session_id, last_message_id),
        ).fetchall()
    finally:
        if own_conn:
            conn.close()
    session = {"id": session_id}
    rows = list(reversed(rows))
    if not rows or rows[-1]["role"] != "assistant":
        return None
    user_turns = sum(1 for row in rows if row["role"] == "user")
    if user_turns < min_user_turns:
        return None
    try:
        idle_for = (datetime.now() - datetime.fromisoformat(rows[-1]["timestamp"])).total_seconds()
    except (TypeError, ValueError):
        return None
    if idle_for < idle_seconds:
        return None
    return {
        "session_id": int(session["id"]),
        "last_message_id": int(rows[-1]["id"]),
        "messages": [{"role": row["role"], "content": row["content"]} for row in rows],
        "user_turns": user_turns,
        "idle_for": idle_for,
    }


# 요약이 연달아 실패하면 체크포인트는 한 건도 안 남는다. 증상은 "daily note 가
# 안 생긴다"뿐이고 로그는 폴링마다 같은 WARNING 한 줄이라, 2026-09-20 실측에서
# 알아채기까지 이틀·4,807회가 걸렸다. 몇 번 연속 실패하면 원인 후보를 짚어
# 크게 알린다.
_SUMMARY_FAILURE_ALERT_AFTER = 3
_SUMMARY_FAILURE_ALERT_EVERY = 60
_summary_failure_streak = 0


def _note_summary_outcome(succeeded: bool, session_id: int) -> None:
    global _summary_failure_streak
    if succeeded:
        if _summary_failure_streak >= _SUMMARY_FAILURE_ALERT_AFTER:
            logger.warning("요약 호출이 %d회 연속 실패 뒤 복구됐다.", _summary_failure_streak)
        _summary_failure_streak = 0
        return
    _summary_failure_streak += 1
    streak = _summary_failure_streak
    if streak < _SUMMARY_FAILURE_ALERT_AFTER or (streak - _SUMMARY_FAILURE_ALERT_AFTER) % _SUMMARY_FAILURE_ALERT_EVERY:
        return
    logger.error(
        "자동 체크포인트 요약이 %d회 연속 실패했다 (session=%d). 그동안 daily note 와 "
        "working memory 가 전혀 갱신되지 않는다. claude CLI 인증을 먼저 확인하라 — "
        "CLAUDE_CONFIG_DIR 가 빈 값이면 CLI 가 자격증명을 못 찾고 exit 1 한다.",
        streak, session_id,
    )


def maybe_auto_checkpoint(
    scope_key: str = CONTINUUM_SCOPE,
    *,
    cwd: str = "",
    idle_seconds: int = 1800,
    min_user_turns: int = 5,
    external_daily_dir: str = "",
    max_per_run: int = 3,
) -> dict:
    """유휴 중인 열린 세션을 닫지 않고 기억·일지를 체크포인트한다.

    세션은 LLM 대화마다 갈리므로 후보가 여럿일 수 있다. 회차당 max_per_run 개까지
    처리하고 나머지는 다음 회차로 넘긴다 — 요약이 세션마다 LLM 호출 1회라서,
    밀린 것을 한 번에 다 돌리면 그 회차가 길어진다.
    """
    if not _AUTO_CHECKPOINT_LOCK.acquire(blocking=False):
        return {"status": "busy"}
    try:
        candidates = _get_auto_checkpoint_candidates(
            scope_key,
            idle_seconds=max(60, int(idle_seconds)),
            min_user_turns=max(1, int(min_user_turns)),
        )
        if not candidates:
            return {"status": "skipped"}

        done = []
        for candidate in candidates[: max(1, int(max_per_run))]:
            result = _summarize_working_memory_with_claude(candidate["messages"])
            _note_summary_outcome(bool(result), candidate["session_id"])
            if not result:
                done.append({"status": "summary_failed", "session_id": candidate["session_id"]})
                continue

            coordinated = checkpoint_open_session(
                candidate["session_id"], scope_key, result["summary"], result["open_intents"],
                cwd=cwd, external_daily_dir=external_daily_dir, source="automatic",
            )
            logger.info(
                "auto checkpoint 완료 scope=%s session=%d turns=%d idle=%ds promoted=%s checkpoint=%s",
                scope_key, candidate["session_id"], candidate["user_turns"],
                int(candidate["idle_for"]), coordinated.get("ltm_promoted"),
                coordinated.get("checkpoint_id"),
            )
            done.append(coordinated)

        remaining = max(0, len(candidates) - len(done))
        # 호출부(테스트 포함)가 단일 결과를 기대하므로 첫 건을 펼쳐 주고,
        # 여러 건을 처리했을 때만 목록을 덧붙인다.
        head = done[0] if done else {"status": "skipped"}
        if len(done) > 1 or remaining:
            return {**head, "checkpoints": done, "remaining": remaining}
        return {**head}
    except Exception:
        logger.exception("auto checkpoint 실패 (scope=%s)", scope_key)
        return {"status": "failed"}
    finally:
        _AUTO_CHECKPOINT_LOCK.release()


_IDLE_CLOSE_LOCK = threading.Lock()


def _parse_local_ts(value) -> Optional[datetime]:
    """'YYYY-MM-DD HH:MM:SS' (localtime, naive) 또는 ISO 문자열을 naive datetime 으로."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _transcript_mtime_index(capture_state) -> dict:
    """CaptureState 가 추적하는 transcript 를 native id 로 찾기 위한 색인.

    Claude 파일명은 <native id>.jsonl, Codex 는 rollout-...-<uuid>.jsonl 이라
    파일명 전체와 끝 36자(uuid)를 모두 키로 건다.
    """
    index: dict[str, list[tuple[str, float]]] = {}
    with capture_state._lock:
        entries = list(capture_state.files.items())
    for path, ent in entries:
        stem = Path(path).stem
        recorded = float(ent.get("mtime", 0) or 0) / 1e9
        for key in {stem, stem[-36:]}:
            if key:
                index.setdefault(key, []).append((path, recorded))
    return index


def _transcript_last_mtime(native: str, index: dict) -> Optional[float]:
    """native id 의 transcript 마지막 수정 시각(epoch 초). CaptureState 가 모르면 None."""
    hits = index.get(native)
    if not hits:
        return None
    latest = 0.0
    for path, recorded in hits:
        try:
            latest = max(latest, os.stat(path).st_mtime)
        except OSError:
            latest = max(latest, recorded)
    return latest


def maybe_idle_close(
    max_per_run: int = 200,
    *,
    scope_key: str | None = None,
    idle_hours: float = 8.0,
    empty_hours: float = 1.0,
    capture_state=None,
    now: datetime | None = None,
) -> dict:
    """오래 조용한 열린 세션을 요약·노트·reflection 없이 닫는다(close_reason='idle').

    규칙: 마지막 활동(MAX(messages.timestamp), 없으면 started_at)이 idle_hours 이상 지났고,
    CaptureState 가 그 native id 의 transcript 를 추적하면 그 mtime 도 idle_hours 이상 지났을 때.
    메시지가 0개인 세션은 empty_hours 를 쓴다. 실행 중인 root CLI 가 소유한 세션은 제외한다.
    ended_at 은 마지막 활동 시각이다(닫은 시각이 아니다).
    같은 대화가 다시 오면 resolve_session_id_by_native 가 새 세션을 continued_from 으로 잇는다.
    """
    if not _IDLE_CLOSE_LOCK.acquire(blocking=False):
        return {"status": "busy"}
    try:
        from core.memory.store import close_idle_session

        now = now or datetime.now()
        idle_cut = now - timedelta(hours=float(idle_hours))
        empty_cut = now - timedelta(hours=float(empty_hours))
        limit = max(1, int(max_per_run))
        # 가장 느슨한 기준(둘 중 이른 시각의 반대)으로 SQL 에서 1차 거른다.
        sql_cut = max(idle_cut, empty_cut).strftime("%Y-%m-%d %H:%M:%S")

        conn = get_connection()
        try:
            params: list = []
            scope_sql = ""
            if scope_key:
                scope_sql = " AND s.scope_key = ?"
                params.append(scope_key)
            rows = conn.execute(
                f"""SELECT id, native_session_id, started_at, last_ts FROM (
                        SELECT s.id AS id, s.native_session_id AS native_session_id,
                               s.started_at AS started_at,
                               (SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = s.id) AS last_ts
                          FROM sessions s
                         WHERE s.ended_at IS NULL{scope_sql}
                           AND NOT EXISTS (
                               SELECT 1 FROM root_cli_owners r
                                WHERE r.status IN ('running','launching')
                                  AND (r.session_id = s.id
                                       OR (COALESCE(s.root_client_token,'') <> ''
                                           AND r.client_token = s.root_client_token)))
                    )
                    WHERE COALESCE(last_ts, started_at) <= ?
                    ORDER BY COALESCE(last_ts, started_at) ASC""",
                (*params, sql_cut),
            ).fetchall()
        finally:
            conn.close()

        if not rows:
            return {"status": "skipped", "closed": 0}

        if capture_state is None:
            try:
                from core.memory.capture_state import CaptureState

                capture_state = CaptureState()
            except Exception:
                capture_state = None
        index = _transcript_mtime_index(capture_state) if capture_state is not None else {}

        closed = 0
        considered = 0
        kept_by_transcript = 0
        for row in rows:
            if closed >= limit:
                break
            has_messages = row["last_ts"] is not None
            last = _parse_local_ts(row["last_ts"] if has_messages else row["started_at"])
            if last is None:
                continue
            cut = idle_cut if has_messages else empty_cut
            if last > cut:
                continue
            considered += 1
            native = str(row["native_session_id"] or "").strip()
            if native and index:
                mtime = _transcript_last_mtime(native, index)
                if mtime is not None and datetime.fromtimestamp(mtime) > cut:
                    kept_by_transcript += 1
                    continue
            if close_idle_session(
                int(row["id"]), "idle", last.strftime("%Y-%m-%d %H:%M:%S"),
                cutoff=cut.strftime("%Y-%m-%d %H:%M:%S"),
            ):
                closed += 1
        if closed:
            logger.info("idle close: %d개 세션 종료 (후보 %d, transcript 활성으로 보류 %d)", closed, considered, kept_by_transcript)
        return {
            "status": "closed" if closed else "skipped",
            "closed": closed,
            "considered": considered,
            "kept_by_transcript": kept_by_transcript,
            "remaining": max(0, considered - kept_by_transcript - closed),
        }
    except Exception:
        logger.exception("idle close 실패")
        return {"status": "failed", "closed": 0}
    finally:
        _IDLE_CLOSE_LOCK.release()


def maybe_promote_async(scope_key: str = CONTINUUM_SCOPE) -> threading.Thread:
    """maybe_promote()를 백그라운드 스레드에서 실행하고 Thread 객체를 반환한다."""
    t = threading.Thread(target=maybe_promote, args=(scope_key,), daemon=True)
    t.start()
    return t


# ── 반성 이벤트 감지 (페르소나 자율 발달용) ─────────────────────────────────
#
# 목표는 "매 세션 강제 반성"이 아니라 "반성할 만한 이벤트를 놓치지 않는 것".
# 판단(있음/없음 + 근거)은 curiosity로 다음 세션에 넘기고, 실제 narrative/persona
# 반영은 대화 중인 진짜 Claude의 완전한 자율 판단에 맡긴다 — 여기선 절대 직접
# update_narrative/update_persona를 호출하지 않는다.
#
# 로컬 Ollama(qwen2.5:1.5b)로는 이 판단(단순 요약보다 미묘한 분류) 신뢰도가
# 낮았음(포맷 무시, 장황한 메타분석). 이 판단은 세션 종료마다 1회뿐이라 빈도가
# 낮으므로, 새 API 키 없이 이미 인증된 claude CLI 세션(OAuth/구독)을 resume해서
# 재사용 — Claude 품질 판단을 얻으면서 새 키 관리 표면은 늘리지 않는다.

# 같은 호출에서 테마(관심사 라벨)도 함께 받는다 — 모델은 이미 대화 전문을 보고
# 있으므로 추가 호출 없이 의미 단위 라벨을 얻을 수 있다. 예전엔 정규식으로 한글
# 명사를 주워 담아 "바탕으로", "완료" 같은 게 관심사 자리에 올라왔다.
_REFLECTION_EVENT_SCHEMA = {
    "type": "object",
    "properties": {
        "detected": {"type": "boolean"},
        "note": {"type": "string"},
        "themes": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 4,
        },
        # 해소된 궁금증 id — 생성만 자동이고 해소는 모델의 자발적 tool 호출에만
        # 의존하던 비대칭 때문에, 전체 이력에서 addressed가 1건뿐이었다.
        "addressed_curiosity_ids": {
            "type": "array",
            "items": {"type": "integer"},
        },
    },
    "required": ["detected", "note", "themes", "addressed_curiosity_ids"],
}

_REFLECTION_SESSION_FILE = Path.home() / ".engram" / "_reflection_session.json"
_REFLECT_TS_FILE = Path.home() / ".engram" / "_reflection_ts.json"

# watchdog(죽은 PID마다 1회)과 stm_bridge.close()가 같은 종료에 대해 동시에
# 들어오는 경우가 있어 프로세스 내 직렬화 — 워터마크 read-modify-write 보호.
_REFLECT_LOCK = threading.Lock()


def _get_last_reflect_ts(scope_key: str) -> Optional[str]:
    try:
        data = json.loads(_REFLECT_TS_FILE.read_text())
        return data.get(scope_key)
    except Exception:
        return None


def _set_last_reflect_ts(scope_key: str, ts: str) -> None:
    """마지막으로 판정한 메시지 시각을 기록 (sqlite datetime 포맷 그대로)."""
    try:
        data: dict = {}
        try:
            data = json.loads(_REFLECT_TS_FILE.read_text())
        except Exception:
            pass
        data[scope_key] = ts
        _REFLECT_TS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _REFLECT_TS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, _REFLECT_TS_FILE)
    except Exception as e:
        logger.warning("reflection ts 저장 실패: %s", e)


def _get_reflectable_messages(scope_key: str, limit: int = _WM_MAX_MESSAGES) -> list[dict]:
    """마지막 판정 이후에 새로 쌓인 메시지만 반환.

    워터마크가 없으면 같은 대화를 종료 때마다 다시 판정해 동일한 curiosity가
    반복 생성된다 — 실제로 그 버그로 같은 항목이 17개까지 쌓였다.
    """
    last_ts = _get_last_reflect_ts(scope_key)
    conn = get_connection()
    try:
        if last_ts:
            rows = conn.execute(
                """SELECT m.role, m.content, m.timestamp
                   FROM messages m JOIN sessions s ON s.id = m.session_id
                   WHERE s.scope_key = ? AND m.timestamp > ?
                   ORDER BY m.timestamp DESC LIMIT ?""",
                (scope_key, last_ts, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT m.role, m.content, m.timestamp
                   FROM messages m JOIN sessions s ON s.id = m.session_id
                   WHERE s.scope_key = ?
                   ORDER BY m.timestamp DESC LIMIT ?""",
                (scope_key, limit),
            ).fetchall()
    finally:
        conn.close()
    return [
        {"role": r["role"], "content": r["content"], "timestamp": r["timestamp"]}
        for r in reversed(rows)
    ]


def _get_reflection_session_id() -> Optional[str]:
    try:
        data = json.loads(_REFLECTION_SESSION_FILE.read_text())
    except Exception:
        return None
    session_id = data.get("persona_session_id")
    if not session_id:
        return None
    # Claude 는 resume 대상을 cwd 의 프로젝트 폴더에서만 찾고, 오래된 transcript 는
    # 스스로 지운다(기본 30일). 파일이 없는 id 로 resume 하면 exit 1 로 매번 실패하고
    # id 는 갱신되지 않는다 — 2026-07-13 에 저장된 id 가 11월까지 그렇게 묶여 있었다.
    # 단발 호출 cwd 가 홈에서 전용 폴더로 옮겨졌으므로 옛 위치의 파일은 한 번 옮긴다.
    if _ensure_reflection_transcript(session_id):
        if data.get("cwd") != "oneshot":
            _set_reflection_session_id(session_id)
        return session_id
    return None


def _ensure_reflection_transcript(session_id: str) -> bool:
    import shutil

    from core.memory.transcript_capture import _claude_dir_name, engram_oneshot_cwd

    projects = Path.home() / ".claude" / "projects"
    src = projects / _claude_dir_name(Path.home()) / f"{session_id}.jsonl"
    dst_dir = projects / _claude_dir_name(engram_oneshot_cwd())
    dst = dst_dir / src.name
    try:
        if dst.is_file():
            return True
        if not src.is_file():
            return False
        dst_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return True
    except OSError as e:
        logger.warning("reflection 세션 transcript 이전 실패: %s", e)
        return False


def _set_reflection_session_id(session_id: str) -> None:
    try:
        _REFLECTION_SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        _REFLECTION_SESSION_FILE.write_text(
            json.dumps({"persona_session_id": session_id, "cwd": "oneshot"})
        )
    except Exception as e:
        logger.warning("reflection session_id 저장 실패: %s", e)


def _read_session_insight_with_claude(msgs: list[dict], pending: list[dict]) -> Optional[dict]:
    """resume 가능한 Claude 세션으로 반성 이벤트·관심사·해소된 궁금증을 한 번에 받는다.

    반환: {"note": str, "themes": list[str], "addressed": list[int]}
    note는 반성 이벤트가 없으면 "". 호출 실패/파싱 실패 시 None.

    이 세션은 매번 resume되므로 과거 회차의 판단 이력이 누적된다 — 페르소나
    발달 판단을 위한 자기만의 지속적 기록이 되는 셈(사용자의 원래 의도인
    "대화를 통한 자율적 성격 발달"에 더 가까움).
    """
    from core.identity.reflection_client import call_claude_resumable

    lines = []
    for m in msgs:
        role = "사용자" if m["role"] == "user" else "AI"
        lines.append(f"{role}: {m['content'][:300]}")

    pending_section = ""
    if pending:
        pending_lines = "\n".join(f"  #{c['id']} {c['topic']} ({c.get('reason', '')[:120]})" for c in pending)
        pending_section = (
            "3) 해소된 궁금증(addressed_curiosity_ids): 아래는 이전 세션에서 남긴 "
            "미해결 궁금증이다. 이번 대화에서 **실제로 다뤄져 해소된** 것의 id만 "
            "배열로 넣어라. 대화에 등장하지 않았거나 스치듯 언급만 됐으면 넣지 마라 "
            "— 확신이 없으면 넣지 않는 쪽이 맞다. 해소된 게 없으면 빈 배열.\n"
            f"{pending_lines}\n\n"
        )
    else:
        pending_section = (
            "3) addressed_curiosity_ids: 미해결 궁금증이 없으므로 빈 배열로 둬라.\n\n"
        )

    prompt = (
        "다음은 방금 끝난 대화의 일부다. 아래 세 가지를 판단해라.\n\n"
        "1) 반성 이벤트: AI 자신의 성격·말투·행동 방식에 대해 사용자가 직접 "
        "의견을 냈거나(칭찬/지적 모두 포함), 대화에 특이하게 강한 감정적 텐션이 "
        "있었거나, AI가 자기 자신에 대해 몰랐던 걸 알게 된 순간이 있는지. "
        "detected는 true/false, note는 감지됐을 때만 한 문장으로 무슨 일이 "
        "있었는지, 없으면 빈 문자열.\n\n"
        "2) 관심사(themes): 이 대화에서 드러난 '지속적 관심사'를 0~4개. "
        "명사 나열이 아니라 의미 단위 라벨이어야 한다 — 예: '기억 연속성', "
        "'말풍선 능동성', '설치 자립성'. 다음은 테마가 아니다: 작업 상태어"
        "('완료', '추가', '수정'), 조사가 붙은 어절, 그냥 언급된 파일·도구 이름. "
        "이번 대화가 잡담이거나 관심사라 할 게 없으면 빈 배열로 둬라. "
        "각 라벨은 20자 이내.\n\n"
        + pending_section
        + "--- 대화 ---\n"
        + "\n".join(lines)
    )
    session_id = _get_reflection_session_id()
    text, new_session_id = call_claude_resumable(prompt, session_id=session_id, json_schema=_REFLECTION_EVENT_SCHEMA)
    if new_session_id and new_session_id != session_id:
        _set_reflection_session_id(new_session_id)
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        logger.warning("reflection event 응답 JSON 파싱 실패: %s", text[:200])
        return None
    if not isinstance(parsed, dict):
        return None

    raw_themes = parsed.get("themes")
    themes = [t for t in raw_themes if isinstance(t, str)] if isinstance(raw_themes, list) else []

    # 모델이 없는 id를 지어내도 실제 pending에 있는 것만 반영한다.
    pending_ids = {c["id"] for c in pending}
    raw_ids = parsed.get("addressed_curiosity_ids")
    addressed = (
        [i for i in raw_ids if isinstance(i, int) and i in pending_ids]
        if isinstance(raw_ids, list)
        else []
    )

    note = ""
    if parsed.get("detected"):
        note = str(parsed.get("note", "")).strip()[:300]
    return {"note": note, "themes": themes, "addressed": addressed}


def flag_reflection_event_from_recent_session(scope_key: str = CONTINUUM_SCOPE) -> bool:
    """세션 종료 시 실행 — 반성 이벤트는 curiosity로, 관심사는 테마로 남긴다.

    narrative/persona는 여기서 절대 직접 수정하지 않는다 — 그건 실제 대화 중인
    모델의 자율 판단 몫이다. 이 함수는 오직 "이런 게 있었다"는 신호만 남긴다.
    반환값은 반성 이벤트 감지 여부(테마만 갱신된 경우는 False).
    """
    with _REFLECT_LOCK:
        msgs = _get_reflectable_messages(scope_key)
        if not msgs:
            logger.debug("reflection skip: 새 메시지 없음 (scope=%s)", scope_key)
            return False

        # 판정 성공/실패와 무관하게 워터마크를 먼저 전진시킨다 — 이벤트가 없던
        # 대화를 다음 종료 때 다시 훑지 않도록.
        _set_last_reflect_ts(scope_key, msgs[-1]["timestamp"])

        from core.identity.curiosity import (
            add_curiosity,
            address_curiosity,
            expire_stale_curiosities,
            get_pending_curiosities,
            purge_processed_curiosities,
        )

        pending = get_pending_curiosities(limit=5)
        insight = _read_session_insight_with_claude(msgs, pending)
        if not insight:
            return False

        if insight["themes"]:
            try:
                from core.identity import update_themes

                applied = update_themes(insight["themes"])
                if applied:
                    logger.info("테마 갱신 (scope=%s): %s", scope_key, ", ".join(applied))
            except Exception:
                logger.exception("테마 갱신 실패 (scope=%s)", scope_key)

        for cid in insight["addressed"]:
            try:
                address_curiosity(cid)
                logger.info("궁금증 #%d 해소 처리 (scope=%s)", cid, scope_key)
            except Exception:
                logger.exception("궁금증 #%d 해소 처리 실패", cid)

        # 아무도 다뤄주지 않은 채 오래 남은 건 자동 폐기 — 큐가 무한정 쌓이면
        # context에 늘 같은 항목만 주입돼 오히려 해소를 방해한다.
        try:
            expired = expire_stale_curiosities()
            if expired:
                logger.info("오래된 궁금증 %d건 자동 폐기", expired)
            purged = purge_processed_curiosities()
            if purged:
                logger.info("처리된 궁금증 %d건 삭제(보존기간 경과)", purged)
        except Exception:
            logger.exception("궁금증 정리 실패")

        note = insight["note"]
        if not note:
            return False

        add_curiosity(
            topic="지난 세션에서 반성할 만한 순간이 있었어",
            reason=note,
        )
        logger.info("reflection event 감지 → curiosity 등록 (scope=%s): %s", scope_key, note[:80])
        return True

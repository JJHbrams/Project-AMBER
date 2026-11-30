"""오래 열려 있는 세션을 일괄 종료한다(일회성 정비). 기본은 dry-run, --apply 를 줘야 쓴다.

남기는 것: 최근 24시간 안에 활동이 있는 세션, 실행 중인 root CLI 가 소유한 세션.
나머지는 ended_at=마지막 활동 시각, close_reason=maintenance_stale 로 닫는다
(요약, daily note, reflection 없음). 마지막 활동은 MAX(messages.timestamp), 메시지가
없으면 started_at 이다. messages.timestamp 는 적재 시각이라 중복 재적재가 세션을 최근처럼
보이게 만든다. 반드시 dedupe_messages.py 를 먼저 돌린 뒤에 실행한다.

보고서에는 scope 별 개수만 들어간다(본문 없음). overlay 가 돌고 있으면 쓰기를 거부한다.

  python scripts/dev/close_stale_sessions.py --db-dir D:/intel_engram                 # dry-run
  python scripts/dev/close_stale_sessions.py --db-dir D:/intel_engram --apply         # 백업 후 적용 + 검증
  python scripts/dev/close_stale_sessions.py --db-dir D:/intel_engram --verify-only   # 검증만
"""

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.memory import transcript_recovery as rec  # noqa: E402

REASON = "maintenance_stale"
KEEP_HOURS = 24.0
_FMT = "%Y-%m-%d %H:%M:%S"

_OPEN_SQL = (
    "SELECT s.id AS id, s.scope_key AS scope_key, s.started_at AS started_at, "
    "(SELECT MAX(m.timestamp) FROM messages m WHERE m.session_id = s.id) AS last_ts, "
    "EXISTS (SELECT 1 FROM root_cli_owners r "
    "WHERE r.status IN ('running','launching') "
    "AND (r.session_id = s.id OR (COALESCE(s.root_client_token,'') <> '' "
    "AND r.client_token = s.root_client_token))) AS running "
    "FROM sessions s WHERE s.ended_at IS NULL"
)


def ensure_close_reason(conn: sqlite3.Connection) -> None:
    """db.py 마이그레이션과 같은 문장. 앱을 거치지 않고 돌리는 스크립트라 여기서도 보장한다."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    if "close_reason" not in cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN close_reason TEXT DEFAULT ''")


def build_plan(db_dir: Path, *, now: Optional[datetime] = None, keep_hours: float = KEEP_HOURS) -> Dict[str, Any]:
    now = now or datetime.now()
    cutoff = now - timedelta(hours=keep_hours)
    conn = rec.open_db(db_dir, readonly=True)
    try:
        rows = conn.execute(_OPEN_SQL).fetchall()
    finally:
        conn.close()
    to_close = []
    scopes: Dict[str, Dict[str, int]] = {}
    for r in rows:
        key = str(r["scope_key"] or "")
        bucket = scopes.setdefault(key, {"open": 0, "close": 0, "keep_recent": 0, "keep_running_root": 0})
        bucket["open"] += 1
        raw = r["last_ts"] or r["started_at"]
        try:
            last = datetime.fromisoformat(str(raw))
        except (TypeError, ValueError):
            last = None
        if r["running"]:
            bucket["keep_running_root"] += 1
        elif last is None or last > cutoff:
            bucket["keep_recent"] += 1
        else:
            bucket["close"] += 1
            to_close.append((int(r["id"]), last.strftime(_FMT)))
    names = ("open", "close", "keep_recent", "keep_running_root")
    totals = {k: sum(b[k] for b in scopes.values()) for k in names}
    return {"to_close": to_close, "by_scope": scopes, "totals": totals}


def apply_plan(db_dir: Path, plan: Dict[str, Any]) -> Dict[str, int]:
    conn = rec.open_db(db_dir, readonly=False)
    try:
        ensure_close_reason(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            closed = 0
            for sid, ended_at in plan["to_close"]:
                closed += conn.execute(
                    # ended_at 은 계획 시점의 마지막 활동이다 - 그 뒤에 메시지가 들어왔으면 닫지 않는다.
                    "UPDATE sessions SET ended_at=?, close_reason=? WHERE id=? AND ended_at IS NULL "
                    "AND datetime(COALESCE((SELECT MAX(timestamp) FROM messages WHERE session_id = sessions.id), "
                    "sessions.started_at)) <= datetime(?)",
                    (ended_at, REASON, sid, ended_at),
                ).rowcount
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
    finally:
        conn.close()
    return {"planned": len(plan["to_close"]), "closed": closed}


def verify(db_dir: Path, planned: Optional[int] = None, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """재계획이 0건이고, apply 직후면 닫힌 수가 예정 이상이고, quick_check 가 ok."""
    problems = []
    rerun = build_plan(db_dir, now=now)
    if rerun["totals"]["close"]:
        problems.append(f"rerun not clean: {rerun['totals']['close']} still closable")
    conn = rec.open_db(db_dir, readonly=True)
    try:
        qc = conn.execute("PRAGMA quick_check").fetchone()[0]
        if qc != "ok":
            problems.append(f"quick_check: {qc}")
        has_col = any(r[1] == "close_reason" for r in conn.execute("PRAGMA table_info(sessions)"))
        closed = 0
        if has_col:
            closed = int(conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE close_reason=?", (REASON,)).fetchone()[0])
    finally:
        conn.close()
    if planned is not None and closed < planned:
        problems.append(f"closed {closed} < planned {planned}")
    return {"ok": not problems, "problems": problems, "closed_with_reason": closed,
            "rerun_totals": rerun["totals"]}


def _write_json(path, data) -> None:
    if path:
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _report(plan: Dict[str, Any]) -> Dict[str, Any]:
    return {"totals": plan["totals"], "by_scope": plan["by_scope"]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db-dir", required=True, help="engram.db 가 있는 디렉터리")
    ap.add_argument("--apply", action="store_true", help="실제로 쓴다(기본은 dry-run)")
    ap.add_argument("--verify-only", action="store_true", help="쓰지 않고 검증만 한다")
    ap.add_argument("--keep-hours", type=float, default=KEEP_HOURS, help="이 시간 안에 활동이 있으면 남긴다(기본 24)")
    ap.add_argument("--backup-dir", default=None, help="기본: <db-dir>/backups/close-stale-<ts>")
    ap.add_argument("--json-out", default=None, help="scope 별 개수만 담긴 JSON 보고서 경로")
    ap.add_argument("--overlay-port", type=int, default=rec.DEFAULT_OVERLAY_PORT)
    args = ap.parse_args(argv)

    db_dir = Path(args.db_dir).resolve()
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(args.backup_dir).resolve() if args.backup_dir else db_dir / "backups" / f"close-stale-{ts}"
    mode = "verify-only" if args.verify_only else ("apply" if args.apply else "dry-run")
    print(f"db-dir : {db_dir}")
    print(f"mode   : {mode}")
    if not rec.engram_db_path(db_dir).exists():
        print("error: engram.db not found", file=sys.stderr)
        return 2
    out: Dict[str, Any] = {"mode": mode}

    if args.verify_only:
        ver = verify(db_dir)
        out["verify"] = ver
        print("verify:", json.dumps(ver))
        _write_json(args.json_out, out)
        return 0 if ver["ok"] else 4

    plan = build_plan(db_dir, keep_hours=args.keep_hours)
    out["plan"] = _report(plan)
    print("plan:", json.dumps(out["plan"]))
    pre = rec.preflight(db_dir, backup_dir.parent, port=args.overlay_port)
    out["preflight"] = pre
    if not args.apply:
        print("preflight (informational in dry-run):", json.dumps(pre))
        _write_json(args.json_out, out)
        return 0

    if not pre["ok"]:
        print("refused:", "; ".join(pre["problems"]), file=sys.stderr)
        _write_json(args.json_out, out)
        return 3
    bk = rec.backup(db_dir, backup_dir)
    out["backup"] = bk
    print("backup:", json.dumps(bk))
    res = apply_plan(db_dir, plan)
    out["apply"] = res
    print("applied:", json.dumps(res))
    ver = verify(db_dir, planned=res["planned"])
    out["verify"] = ver
    print("verify:", json.dumps(ver))
    _write_json(args.json_out, out)
    return 0 if ver["ok"] and res["closed"] == res["planned"] else 4


if __name__ == "__main__":
    sys.exit(main())

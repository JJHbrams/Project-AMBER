"""transcript 에서 누락된 사용자 턴을 engram.db / archive.db 로 복구한다.

기본은 dry-run 이다. --apply 를 명시해야 쓴다. 모든 DB 접근은 --db-dir 로만 한다.
보고서와 로그에는 메시지 본문이 들어가지 않는다(숫자, id, 상태만).

  python scripts/dev/recover_transcript_user_turns.py --db-dir D:/intel_engram
  python scripts/dev/recover_transcript_user_turns.py --db-dir D:/intel_engram --apply
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.memory import transcript_recovery as rec  # noqa: E402

_COLUMNS = [
    ("session_id", "sess"), ("state", "state"), ("status", "status"),
    ("existing_user", "u"), ("existing_assistant", "a"), ("recover", "recov"),
    ("reorder", "reord"), ("duplicate", "dup"), ("tag", "tag"), ("unmapped", "unmap"),
    ("watermark_old", "W_old"), ("watermark_new", "W_new"),
    ("checkpoint_candidate_after", "cp_after"),
]


def print_table(report: dict, only_active: bool = True) -> None:
    rows = report["sessions"]
    if only_active:
        rows = [r for r in rows if r["status"] != "noop" or r["unmapped"] or r["duplicate"]]
    widths = [max(len(h), *(len(str(r[k])) for r in rows)) if rows else len(h) for k, h in _COLUMNS]
    print("  ".join(h.ljust(w) for (k, h), w in zip(_COLUMNS, widths)))
    for r in rows:
        print("  ".join(str(r[k]).ljust(w) for (k, h), w in zip(_COLUMNS, widths)))
    missing = [r["session_id"] for r in report["sessions"] if not r["transcript_found"]]
    if missing:
        print(f"no transcript: {len(missing)} sessions (first ids: {missing[:10]})")
    print("totals:", json.dumps(report["totals"]))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db-dir", required=True, help="engram.db / archive.db 가 있는 디렉터리")
    ap.add_argument("--claude-home", default=str(Path.home() / ".claude"))
    ap.add_argument("--apply", action="store_true", help="실제로 쓴다(기본은 dry-run)")
    ap.add_argument("--backup-dir", default=None, help="기본: <db-dir>/backups/recover-<ts>")
    ap.add_argument("--session-id", type=int, action="append", default=None)
    ap.add_argument("--json-out", default=None, help="본문 없는 JSON 보고서 경로")
    ap.add_argument("--overlay-port", type=int, default=rec.DEFAULT_OVERLAY_PORT)
    args = ap.parse_args(argv)

    db_dir = Path(args.db_dir).resolve()
    projects_root = Path(args.claude_home).resolve() / "projects"
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(args.backup_dir).resolve() if args.backup_dir else db_dir / "backups" / f"recover-{ts}"
    print(f"db-dir        : {db_dir}")
    print(f"engram.db     : {rec.engram_db_path(db_dir)}")
    print(f"archive.db    : {db_dir / 'archive.db'}")
    print(f"transcripts   : {projects_root}")
    print(f"mode          : {'APPLY' if args.apply else 'dry-run'}")
    if not rec.engram_db_path(db_dir).exists():
        print("error: engram.db not found", file=sys.stderr)
        return 2

    plan = rec.build_plan(db_dir, projects_root, session_ids=args.session_id)
    report = plan.report()
    print_table(report)

    out = {"mode": "apply" if args.apply else "dry-run", "plan": report}
    if not args.apply:
        pre = rec.preflight(db_dir, backup_dir.parent, port=args.overlay_port)
        print("preflight (informational in dry-run):", json.dumps(pre))
        out["preflight"] = pre
    else:
        pre = rec.preflight(db_dir, backup_dir.parent, port=args.overlay_port)
        out["preflight"] = pre
        if not pre["ok"]:
            print("refused:", "; ".join(pre["problems"]), file=sys.stderr)
            _write_json(args.json_out, out)
            return 3
        bk = rec.backup(db_dir, backup_dir)
        print("backup:", json.dumps(bk))
        out["backup"] = bk
        result = rec.apply_plan(db_dir, plan)
        out["apply"] = result
        print("applied:", json.dumps({"sessions": len(result["sessions"]),
                                      "ok": sum(1 for r in result["sessions"] if r.get("applied")),
                                      "archive": result["archive"]}))
        ver = rec.verify(db_dir, projects_root, plan, result, session_ids=args.session_id)
        out["verify"] = ver
        print("verify:", json.dumps({"ok": ver["ok"], "problems": ver["problems"]}))
        if not ver["ok"]:
            _write_json(args.json_out, out)
            return 4
    _write_json(args.json_out, out)
    return 0


def _write_json(path, data) -> None:
    if path:
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())

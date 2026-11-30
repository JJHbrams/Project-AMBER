"""messages / archive.turns 중복 행 정리(일회성). 기본은 dry-run, --apply 를 줘야 쓴다.

D1(같은 세션 안 uuid 없는 동일 행)만 적용한다. D2(세션 가로지른 3연속 재적재)는
세어서 보고만 하고, --apply-d2 를 함께 줘야 지운다.
보고서와 로그에는 개수만 들어간다(본문 없음). overlay 가 돌고 있으면 쓰기를 거부한다.

  python scripts/dev/dedupe_messages.py --db-dir D:/intel_engram                 # dry-run
  python scripts/dev/dedupe_messages.py --db-dir D:/intel_engram --apply         # 백업 후 적용 + 검증
  python scripts/dev/dedupe_messages.py --db-dir D:/intel_engram --verify-only   # 검증만
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.memory import message_dedupe as dd  # noqa: E402
from core.memory import transcript_recovery as rec  # noqa: E402


def _write_json(path, data) -> None:
    if path:
        Path(path).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db-dir", required=True, help="engram.db / archive.db 가 있는 디렉터리")
    ap.add_argument("--apply", action="store_true", help="실제로 쓴다(기본은 dry-run)")
    ap.add_argument("--apply-d2", action="store_true", help="D2(세션 가로지른 재적재)도 지운다. --apply 와 함께만 의미가 있다")
    ap.add_argument("--vacuum", action="store_true", help="적용 뒤 VACUUM")
    ap.add_argument("--verify-only", action="store_true", help="쓰지 않고 검증만 한다")
    ap.add_argument("--backup-dir", default=None, help="기본: <db-dir>/backups/dedupe-<ts>")
    ap.add_argument("--json-out", default=None, help="개수만 담긴 JSON 보고서 경로")
    ap.add_argument("--overlay-port", type=int, default=rec.DEFAULT_OVERLAY_PORT)
    args = ap.parse_args(argv)

    db_dir = Path(args.db_dir).resolve()
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_dir = Path(args.backup_dir).resolve() if args.backup_dir else db_dir / "backups" / f"dedupe-{ts}"
    mode = "verify-only" if args.verify_only else ("apply" if args.apply else "dry-run")
    print(f"db-dir : {db_dir}")
    print(f"mode   : {mode}")
    if not rec.engram_db_path(db_dir).exists():
        print("error: engram.db not found", file=sys.stderr)
        return 2
    out = {"mode": mode}

    if args.verify_only:
        ver = dd.verify(db_dir)
        out["verify"] = ver
        print("verify:", json.dumps(ver))
        _write_json(args.json_out, out)
        return 0 if ver["ok"] else 4

    eplan = dd.plan_engram(db_dir)
    aplan = dd.plan_archive(db_dir)
    out["engram"] = eplan["counts"]
    out["archive"] = aplan["counts"]
    print("engram.db:", json.dumps(eplan["counts"]))
    print("archive.db:", json.dumps(aplan["counts"]))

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

    # engram.db -> archive.db -> persona 포인터 순서로, 각각 별도 트랜잭션.
    e_res = dd.apply_engram(db_dir, eplan, apply_d2=args.apply_d2)
    out["apply_engram"] = e_res
    print("applied engram:", json.dumps(e_res))
    a_res = dd.apply_archive(db_dir, aplan, apply_d2=args.apply_d2)
    out["apply_archive"] = a_res
    print("applied archive:", json.dumps(a_res))
    out["persona_pointers_remapped"] = dd.apply_persona_remap(db_dir, aplan["persona_remap"])
    if args.vacuum:
        out["vacuum"] = dd.vacuum(db_dir)
        print("vacuum:", json.dumps(out["vacuum"]))

    ver = dd.verify(db_dir)
    out["verify"] = ver
    print("verify:", json.dumps(ver))
    _write_json(args.json_out, out)
    return 0 if ver["ok"] and not e_res["sessions_skipped"] else 4


if __name__ == "__main__":
    sys.exit(main())

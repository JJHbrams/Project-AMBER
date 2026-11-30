"""transcript 캡처의 파일별 읽기 위치를 디스크에 남긴다.

프로세스가 재시작해도 이어 읽으려면 offset 이 필요하다. 예전엔 메모리에만 있어서
재시작할 때마다 0 부터 다시 읽었고(재적재는 source_uuid 로 걸러졌지만 비용이 컸다),
오버레이가 꺼진 동안의 입력은 아예 기준점이 없었다.

규칙:
  * 상태 파일이 아예 없는 첫 기동은 "부트스트랩"이다 — 이미 있는 파일은 전부
    offset=현재 크기로 시작한다(과거분은 복구 도구의 몫이다. 수천 개 파일을 한꺼번에
    재전송하지 않는다). 그 뒤로 처음 보는 파일은 0 부터 읽는다(새 대화다).
  * 파일 신원(ino)이 바뀌었거나 크기가 offset 보다 작으면 교체·축소된 것이라 0 으로
    되돌린다. Windows 의 DirEntry.stat() 은 ino 가 0 이라, 양쪽이 모두 0 이 아닐
    때만 비교한다.
  * 저장은 tmp 파일에 쓴 뒤 os.replace 로 바꿔 끼운다(부분 기록 방지). 내용이 바뀌었을
    때만 쓴다.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

log = logging.getLogger(__name__)

STATE_VERSION = 1


def default_state_path() -> Path:
    return Path.home() / ".engram" / "state" / "transcript_capture.json"


class CaptureState:
    def __init__(self, path: "str | Path | None" = None) -> None:
        self.path = Path(path) if path is not None else default_state_path()
        self.files: Dict[str, Dict[str, Any]] = {}
        self.bootstrapped_at: Optional[str] = None
        self.needs_bootstrap = True
        self._dirty = False
        self._lock = threading.RLock()
        self._load()

    # ── 로드 / 저장 ──────────────────────────────────────────────

    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning("[capture-state] 상태 파일을 읽지 못함: %s", exc)
            return
        try:
            data = json.loads(raw)
            files = data["files"]
            if not isinstance(files, dict):
                raise ValueError("files is not a dict")
        except (ValueError, KeyError, TypeError) as exc:
            # 깨진 파일은 옆으로 치우고 첫 기동처럼 시작한다. 지금 offset 을 모르므로
            # 0 부터 읽으면 수천 개 파일을 재전송한다 — 부트스트랩이 낫다.
            aside = self.path.with_suffix(self.path.suffix + ".corrupt")
            try:
                os.replace(self.path, aside)
            except OSError:
                pass
            log.warning("[capture-state] 상태 파일이 깨져 부트스트랩으로 시작: %s (보관: %s)", exc, aside)
            return
        self.files = {str(k): dict(v) for k, v in files.items() if isinstance(v, dict)}
        self.bootstrapped_at = data.get("bootstrapped_at")
        self.needs_bootstrap = False

    def save(self, force: bool = False) -> bool:
        """바뀐 게 있을 때만 원자적으로 쓴다. 썼으면 True."""
        with self._lock:
            if not self._dirty and not force:
                return False
            payload = {
                "version": STATE_VERSION,
                "bootstrapped_at": self.bootstrapped_at,
                "files": self.files,
            }
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        with self._lock:
            self._dirty = False
        return True

    @property
    def dirty(self) -> bool:
        return self._dirty

    # ── 조회 / 갱신 ──────────────────────────────────────────────

    def get(self, path: "str | Path") -> Optional[Dict[str, Any]]:
        with self._lock:
            ent = self.files.get(str(path))
            return dict(ent) if ent is not None else None

    def offset(self, path: "str | Path") -> int:
        ent = self.get(path)
        return int(ent["offset"]) if ent else 0

    def tracked(self) -> int:
        return len(self.files)

    def pending_bytes(self) -> int:
        with self._lock:
            return sum(max(0, int(e.get("size", 0)) - int(e.get("offset", 0))) for e in self.files.values())

    def update(self, path: "str | Path", offset: int, st: Optional[os.stat_result] = None,
               size: Optional[int] = None, mtime_ns: Optional[int] = None) -> None:
        """offset 과 파일 신원을 기록한다. 값이 그대로면 아무것도 하지 않는다."""
        key = str(path)
        with self._lock:
            old = self.files.get(key)
            new: Dict[str, Any] = {
                "offset": int(offset),
                "dev": int(st.st_dev) if st is not None else (old or {}).get("dev", 0),
                "ino": int(st.st_ino) if st is not None else (old or {}).get("ino", 0),
                "size": int(st.st_size) if st is not None else int(size if size is not None else (old or {}).get("size", 0)),
                "mtime": int(st.st_mtime_ns) if st is not None else int(mtime_ns if mtime_ns is not None else (old or {}).get("mtime", 0)),
            }
            if old is not None and all(old.get(k) == v for k, v in new.items()):
                return
            new["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            self.files[key] = new
            self._dirty = True

    def needs_reset(self, path: "str | Path", st: os.stat_result) -> bool:
        """저장된 신원과 달라졌거나(교체) 줄어들었으면(축소) True."""
        ent = self.get(path)
        if ent is None:
            return False
        if st.st_size < int(ent.get("offset", 0)):
            return True
        old_ino, new_ino = int(ent.get("ino", 0) or 0), int(st.st_ino or 0)
        if old_ino and new_ino and old_ino != new_ino:
            return True
        old_dev, new_dev = int(ent.get("dev", 0) or 0), int(st.st_dev or 0)
        if old_dev and new_dev and old_dev != new_dev:
            return True
        return False

    def bootstrap(self, entries: Iterable[Any]) -> int:
        """첫 기동: 존재하는 파일 전부 offset=현재 크기. 처리한 파일 수를 돌려준다."""
        n = 0
        with self._lock:
            for e in entries:
                key = str(e.path)
                self.files[key] = {
                    "offset": int(e.size),
                    "dev": 0,
                    "ino": 0,
                    "size": int(e.size),
                    "mtime": int(e.mtime_ns),
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
                n += 1
            self.bootstrapped_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            self.needs_bootstrap = False
            self._dirty = True
        log.info("[capture-state] 부트스트랩 완료: bootstrapped_at=%s, 기존 파일 %d개를 현재 크기부터 추적",
                 self.bootstrapped_at, n)
        return n

    def prune(self, existing: Iterable[str]) -> int:
        """디스크에서 사라진 경로를 상태에서 지운다."""
        keep = set(existing)
        with self._lock:
            gone = [k for k in self.files if k not in keep]
            for k in gone:
                del self.files[k]
            if gone:
                self._dirty = True
        return len(gone)

"""로그 파일 회전·보관. 모든 함수는 실패해도 예외를 던지지 않는다(로그만 남긴다).

Windows 에서는 다른 핸들이 열어 둔 파일을 rename 할 수 없다(PermissionError). 그 경우 회전을
다음 기회로 미루고, 반복해서 실패하면 copy-truncate 로 크기를 줄인다.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Iterable, Sequence

_log = logging.getLogger(__name__)

MB = 1024 * 1024
RECENT_SKIP_SECS = 600

DEFAULT_RETENTION: dict = {
    "mcp_log_max_mb": 20,
    "mcp_log_backups": 3,
    "overlay_log_max_mb": 10,
    "overlay_log_backups": 5,
    "logs_total_cap_mb": 200,
    "logs_exclude": ["remote-audit.jsonl", "remote-provision-*"],
    "rules": [
        {"pattern": "overlay-*.log*", "max_age_days": 14, "max_count": 30},
        {"pattern": "session-*.log", "max_age_days": 14, "max_count": 200},
        {"pattern": "crash-*.log", "max_age_days": 14, "max_count": 200},
        {"pattern": "configure-*.log", "max_age_days": 30, "max_count": 20},
    ],
}


def retention_settings(cfg: dict | None = None) -> dict:
    """cfg 의 logging.retention 을 기본값 위에 얹어 돌려준다. 잘못된 값은 기본값."""
    out = {k: (list(v) if isinstance(v, list) else v) for k, v in DEFAULT_RETENTION.items()}
    try:
        user = ((cfg or {}).get("logging") or {}).get("retention") or {}
        if isinstance(user, dict):
            for key, default in DEFAULT_RETENTION.items():
                if key not in user:
                    continue
                value = user[key]
                if isinstance(default, (int, float)) and not isinstance(default, bool):
                    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                        out[key] = value
                elif isinstance(value, list):
                    out[key] = value
    except Exception as exc:
        _log.warning("[log_retention] 설정 해석 실패, 기본값 사용: %s", exc)
    return out


def _backup_name(path: Path, index: int) -> Path:
    return path.with_name(f"{path.name}.{index}")


def _shift_chain(path: Path, backups: int) -> None:
    """path.(N-1) 을 path.N 으로, ... path.1 을 path.2 로 민다. 가장 오래된 것은 덮어쓴다."""
    backups = max(1, int(backups))
    oldest = _backup_name(path, backups)
    if oldest.exists():
        oldest.unlink()
    for i in range(backups - 1, 0, -1):
        src = _backup_name(path, i)
        if src.exists():
            os.replace(src, _backup_name(path, i + 1))


def rotate_if_large(path, max_bytes: int, backups: int = 3) -> bool:
    """path 가 max_bytes 를 넘으면 rename 체인으로 회전한다. 회전했으면 True.

    기존 큰 파일은 지우지 않고 .1 로 보존한다. 파일이 열려 있어 rename 이 안 되면 아무것도
    건드리지 않고 False(다음 기회로 미룸).
    """
    try:
        p = Path(path)
        if max_bytes <= 0 or not p.exists() or p.stat().st_size <= max_bytes:
            return False
        pending = p.with_name(p.name + ".rotating")
        try:
            os.replace(p, pending)
        except OSError as exc:
            _log.info("[log_retention] %s 회전 보류(열려 있음): %s", p.name, exc)
            return False
        try:
            _shift_chain(p, backups)
            os.replace(pending, _backup_name(p, 1))
        except Exception as exc:
            _log.warning("[log_retention] %s 체인 이동 실패: %s", p.name, exc)
            try:
                if not p.exists():
                    os.replace(pending, p)
            except Exception:
                pass
            return False
        return True
    except Exception as exc:
        _log.warning("[log_retention] rotate_if_large 실패: %s", exc)
        return False


def copy_truncate(path, backups: int = 3, max_bytes: int = 0) -> bool:
    """path 를 .1 로 복사한 뒤 길이를 0 으로 줄인다(열린 핸들 유지). 성공 시 True.

    max_bytes>0 이면 그 이하일 때는 아무것도 하지 않는다.
    """
    try:
        p = Path(path)
        if not p.exists() or (max_bytes > 0 and p.stat().st_size <= max_bytes):
            return False
        _shift_chain(p, backups)
        shutil.copyfile(p, _backup_name(p, 1))
        with open(p, "r+b") as fh:
            fh.truncate(0)
        return True
    except Exception as exc:
        _log.warning("[log_retention] copy_truncate 실패(%s): %s", path, exc)
        return False


class SafeRotatingFileHandler(logging.FileHandler):
    """rename 이 PermissionError 면 예외 없이 미루고, 반복 실패하면 copy-truncate 하는 핸들러."""

    CHECK_EVERY = 20
    COPY_TRUNCATE_AFTER = 3
    RETRY_DELAY_SECS = 30.0

    def __init__(self, filename, max_bytes: int, backups: int = 3, encoding: str = "utf-8") -> None:
        super().__init__(str(filename), mode="a", encoding=encoding, delay=True)
        self.max_bytes = int(max_bytes)
        self.backups = int(backups)
        self._since_check = self.CHECK_EVERY  # 첫 기록 때 바로 점검(기존 대형 파일 보존 회전)
        self._failures = 0
        self._retry_at = 0.0

    def emit(self, record) -> None:
        try:
            self._maybe_rotate()
        except Exception:
            pass
        super().emit(record)

    def _maybe_rotate(self) -> None:
        if self.max_bytes <= 0:
            return
        self._since_check += 1
        if self._since_check < self.CHECK_EVERY:
            return
        self._since_check = 0
        if time.monotonic() < self._retry_at:
            return
        path = Path(self.baseFilename)
        try:
            if not path.exists() or path.stat().st_size <= self.max_bytes:
                self._failures = 0
                return
        except OSError:
            return
        self.acquire()
        try:
            if self.stream is not None:
                try:
                    self.stream.close()
                except Exception:
                    pass
                self.stream = None
            if rotate_if_large(path, self.max_bytes, self.backups):
                self._failures = 0
                return
            self._failures += 1
            self._retry_at = time.monotonic() + self.RETRY_DELAY_SECS
            if self._failures >= self.COPY_TRUNCATE_AFTER and copy_truncate(path, self.backups, self.max_bytes):
                self._failures = 0
        finally:
            self.release()


def _recent(path: Path, now: float, skip_secs: float) -> bool:
    try:
        return now - path.stat().st_mtime < skip_secs
    except OSError:
        return True


def prune_dir(
    directory,
    rules: Sequence[dict],
    exclude: Iterable[str] = (),
    total_cap: int = 0,
    now: float | None = None,
    skip_recent_secs: float = RECENT_SKIP_SECS,
) -> list[Path]:
    """규칙(pattern, max_age_days, max_count)대로 오래된 파일을 지우고 총량 상한을 맞춘다.

    exclude 에 맞는 파일은 지우지 않는다. 최근 skip_recent_secs 초 내 수정된 파일도 건너뛴다.
    지운 경로 목록을 돌려준다.
    """
    removed: list[Path] = []
    try:
        root = Path(directory)
        if not root.is_dir():
            return removed
        now = time.time() if now is None else now
        excl = list(exclude)

        def excluded(name: str) -> bool:
            return any(fnmatch.fnmatch(name, pat) for pat in excl)

        def delete(f: Path) -> bool:
            try:
                f.unlink()
                removed.append(f)
                return True
            except Exception as exc:
                _log.info("[log_retention] 삭제 실패 %s: %s", f.name, exc)
                return False

        def entries() -> list[tuple[Path, float, int]]:
            out = []
            for f in root.iterdir():
                try:
                    if f.is_file():
                        st = f.stat()
                        out.append((f, st.st_mtime, st.st_size))
                except OSError:
                    continue
            return out

        for rule in rules:
            pattern = str(rule.get("pattern", ""))
            if not pattern:
                continue
            max_age = rule.get("max_age_days")
            max_count = rule.get("max_count")
            matched = [
                (f, m) for f, m, _ in entries()
                if fnmatch.fnmatch(f.name, pattern) and not excluded(f.name)
            ]
            matched.sort(key=lambda item: item[1], reverse=True)  # 최신 먼저
            for idx, (f, mtime) in enumerate(matched):
                too_old = max_age is not None and now - mtime > float(max_age) * 86400
                too_many = max_count is not None and idx >= int(max_count)
                if (too_old or too_many) and not _recent(f, now, skip_recent_secs):
                    delete(f)

        if total_cap and total_cap > 0:
            items = entries()
            total = sum(size for _, _, size in items)
            for f, mtime, size in sorted(items, key=lambda it: it[1]):
                if total <= total_cap:
                    break
                if excluded(f.name) or _recent(f, now, skip_recent_secs):
                    continue
                if delete(f):
                    total -= size
    except Exception as exc:
        _log.warning("[log_retention] prune_dir 실패: %s", exc)
    return removed


def prune_engram_logs(logs_dir, settings: dict | None = None) -> list[Path]:
    """설정(retention_settings)대로 logs 폴더를 정리한다."""
    s = settings or retention_settings()
    return prune_dir(
        logs_dir,
        s["rules"],
        exclude=s["logs_exclude"],
        total_cap=int(float(s["logs_total_cap_mb"]) * MB),
    )


def start_prune_thread(logs_dir, settings: dict | None = None, interval_secs: float = 86400.0) -> threading.Thread:
    """기동 시 한 번, 이후 interval_secs 마다 정리하는 데몬 스레드."""

    def _loop() -> None:
        while True:
            try:
                prune_engram_logs(logs_dir, settings)
            except Exception:
                pass
            time.sleep(interval_secs)

    t = threading.Thread(target=_loop, name="engram-log-prune", daemon=True)
    t.start()
    return t

"""transcript(.jsonl) 를 감시해 새 줄을 sink 로 흘려보내는 tailer.

예전 캡처 루프는 5초마다 ~/.claude/projects 의 *.jsonl 수천 개를 glob + stat 해서
가장 최근 파일 하나만 이어 읽었다 - 상시 CPU 를 먹고, 동시에 여러 세션이 쓰면 한
파일만 따라가 나머지 입력을 놓쳤다. 여기서는:

  * 파일마다 offset 을 따로 들고(CaptureState, 디스크 영속) 전부 이어 읽는다.
  * watchdog 이 있으면 변경 이벤트로 dirty 집합만 처리한다. 없거나 시작에 실패하면
    polling 으로 내려간다. 어느 쪽이든 안전망이 따로 있다.
      - 최근에 바뀐 파일(hot_window_secs 이내)은 poll_secs 마다 os.stat 으로 확인
      - full_scan_secs 마다 os.scandir 로 전체를 훑어 놓친 변경을 줍는다
  * sink 가 성공(예외 없이 반환)한 뒤에만 offset 을 전진·저장한다. 일시 오류(예외)는
    그 파일만 지수 백오프(최대 60초)로 미루고 다른 파일은 계속 간다. sink 가
    skipped_permanent 를 알리면 재시도해도 소용없다는 뜻이라 건너뛰고 전진한다.
    재전송은 messages.source_uuid 고유 인덱스 덕에 무해하다.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from core.config.runtime_config import get_cfg_value
from core.memory.capture_state import CaptureState
from core.memory.transcript_capture import (
    TranscriptFile,
    extract_turn_records,
    extract_turn_records_with_ends,
    is_engram_internal_project_dir,
    read_new_line_spans,
    read_new_lines_bin,
    scan_transcripts,
)
from core.observability import liveness

log = logging.getLogger(__name__)

try:  # watchdog 은 선택 의존성이다. 없으면 polling.
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer
except Exception:  # pragma: no cover - 환경에 따라 다름
    FileSystemEventHandler = object  # type: ignore[assignment,misc]
    Observer = None  # type: ignore[assignment]

LIVENESS_NAME = "capture"
_MAX_BACKOFF = 60.0
_SAVE_MIN_INTERVAL = 5.0
def _is_record_specific_error(exc: BaseException) -> bool:
    """레코드 자체 때문에 나는 오류만 True. sink 장애(잠금·I/O·연결)는 절대 레코드를 버리게 하지 않는다."""
    if getattr(exc, "permanent", False) is True:  # sink 가 영구 오류로 명시 분류
        return True
    if isinstance(exc, (OSError, TimeoutError, ConnectionError)):
        return False
    if isinstance(exc, (sqlite3.IntegrityError, sqlite3.DataError, sqlite3.InterfaceError)):
        return True
    if isinstance(exc, sqlite3.DatabaseError):  # OperationalError 등 나머지
        return False
    return isinstance(exc, (UnicodeError, ValueError, TypeError))  # UnicodeError 는 ValueError 하위


_POISON_AFTER = 5 # 같은 (path, offset)에서 이만큼 연속 실패하면 레코드 단위 전송으로 전환

Sink = Callable[[List[Dict[str, Any]]], Optional[Dict[str, Any]]]


class _Handler(FileSystemEventHandler):  # type: ignore[misc,valid-type]
    def __init__(self, tailer: "TranscriptTailer") -> None:
        super().__init__()
        self._tailer = tailer

    def _hit(self, path: Any) -> None:
        if path:
            self._tailer._note_event(str(path))

    def on_created(self, event):
        if not event.is_directory:
            self._hit(event.src_path)

    def on_modified(self, event):
        if not event.is_directory:
            self._hit(event.src_path)

    def on_moved(self, event):
        if not event.is_directory:
            self._hit(getattr(event, "dest_path", None))


class TranscriptTailer:
    def __init__(
        self,
        claude_home: "Path | str | None",
        sink: Sink,
        state_path: "str | Path | None" = None,
        *,
        poll_secs: Optional[float] = None,
        hot_window_secs: Optional[float] = None,
        full_scan_secs: Optional[float] = None,
        max_read_bytes: Optional[int] = None,
        batch_max_records: Optional[int] = None,
        stale_after_secs: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.claude_home = Path(claude_home) if claude_home is not None else Path.home() / ".claude"
        self.root = self.claude_home / "projects"
        self.sink = sink
        self.poll_secs = float(poll_secs if poll_secs is not None else get_cfg_value("memory.capture.poll_secs", 3))
        self.hot_window_secs = float(
            hot_window_secs if hot_window_secs is not None else get_cfg_value("memory.capture.hot_window_secs", 600))
        self.full_scan_secs = float(
            full_scan_secs if full_scan_secs is not None else get_cfg_value("memory.capture.full_scan_secs", 180))
        self.max_read_bytes = int(
            max_read_bytes if max_read_bytes is not None else get_cfg_value("memory.capture.max_read_bytes", 4194304))
        self.batch_max_records = max(1, int(
            batch_max_records if batch_max_records is not None else get_cfg_value("memory.capture.batch_max_records", 200)))
        self.stale_after_secs = float(
            stale_after_secs if stale_after_secs is not None else get_cfg_value("memory.capture.stale_after_secs", 900))
        self._clock = clock

        self.state = CaptureState(state_path)
        self._lock = threading.Lock()
        self._dirty: Set[str] = set()
        self._hot: Dict[str, float] = {}  # path -> 마지막 변경 관측 시각
        # path -> (연속 실패, 다음 시도 시각, 최초 실패 시각)
        self._backoff: Dict[str, tuple] = {}
        self._same_offset: Dict[str, tuple] = {}  # path -> (실패한 offset, 그 offset 연속 실패 수)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._observer: Any = None
        self._next_full = 0.0
        self._next_hot = 0.0
        self._last_save = 0.0
        self.mode = "polling"
        self.last_scan_at: Optional[float] = None
        self.skipped_permanent = 0
        self.saved = 0
        self.duplicate = 0
        self.poison_skipped = 0
        liveness.register(LIVENESS_NAME, self.stale_after_secs)

    # ── 이벤트 ──────────────────────────────────────────────────

    def _is_transcript_path(self, path: str) -> bool:
        """projects/<project>/<session>.jsonl 깊이 2 만. 내부 oneshot 폴더는 제외."""
        if not path.endswith(".jsonl"):
            return False
        p = Path(path)
        if p.parent.parent != self.root:
            return False
        return not is_engram_internal_project_dir(p.parent)

    def _note_event(self, path: str) -> None:
        if not self._is_transcript_path(path):
            return
        with self._lock:
            self._dirty.add(path)
        self._wake.set()

    def mark_dirty(self, path: "str | Path") -> None:
        self._note_event(str(path))

    # ── watchdog ────────────────────────────────────────────────

    def _ensure_observer(self) -> None:
        if self._observer is not None:
            try:
                if self._observer.is_alive():
                    self.mode = "watchdog"
                    return
            except Exception:
                pass
            self._observer = None
        self.mode = "polling"
        if Observer is None or not self.root.is_dir():
            return
        try:
            obs = Observer()
            obs.schedule(_Handler(self), str(self.root), recursive=True)
            obs.daemon = True
            obs.start()
            self._observer = obs
            self.mode = "watchdog"
            log.info("[capture] watchdog 감시 시작: %s", self.root)
        except Exception as exc:
            log.warning("[capture] watchdog 시작 실패, polling 으로 동작: %s", exc)
            self._observer = None
            self.mode = "polling"

    # ── 한 파일 처리 ────────────────────────────────────────────

    def _account(self, res: Optional[Dict[str, Any]], path: str) -> None:
        res = res or {}
        self.saved += int(res.get("saved", 0) or 0)
        self.duplicate += int(res.get("duplicate", 0) or 0)
        skipped = int(res.get("skipped_permanent", 0) or 0)
        if skipped:
            self.skipped_permanent += skipped
            log.warning("[capture] 영구 오류 %d건 건너뜀: %s", skipped, path)

    @staticmethod
    def _line_number_at(path: str, offset: int) -> int:
        """offset 에서 시작하는 줄의 1-기반 줄 번호(내용은 읽어도 보관·출력하지 않는다)."""
        n = 0
        remaining = offset
        with open(path, "rb") as f:
            while remaining > 0:
                buf = f.read(min(1 << 20, remaining))
                if not buf:
                    break
                n += buf.count(b"\n")
                remaining -= len(buf)
        return n + 1

    def _process_per_record(self, path: str, offset: int, st: Any) -> int:
        """독살 레코드 탈출구: 한 건씩 보내고, 한 건이 계속 실패하면 건너뛴다.

        성공·건너뜀마다 offset 을 바로 저장한다. 건너뛴 직후 다음 레코드까지 실패하면
        레코드 문제가 아니라 sink 장애로 보고 예외를 올려(offset 은 거기까지 유지) 백오프로
        돌아간다 - 장애 중에 멀쩡한 줄을 줄줄이 버리지 않기 위해서다.
        """
        end_off, spans = read_new_line_spans(path, offset, self.max_read_bytes)
        pairs = extract_turn_records_with_ends(spans)
        pos = offset
        just_skipped = False
        for rec, end in pairs:
            try:
                self._account(self.sink([rec]), path)
            except Exception as exc:
                if not _is_record_specific_error(exc):
                    raise  # 환경·일시 오류: 레코드를 버리지 않고 백오프로 돌아간다
                if just_skipped:
                    raise
                self.poison_skipped += 1
                just_skipped = True
                log.warning(
                    "[capture] 독살 레코드 건너뜀: %s 줄 %d uuid=%s (%s)",
                    Path(path).name, self._line_number_at(path, pos), rec.get("uuid") or "-",
                    type(exc).__name__)
            else:
                just_skipped = False
            pos = end
            self.state.update(path, pos, st)
        return end_off

    def _process_file(self, path: str, now: float, per_record: bool = False) -> bool:
        """새 줄을 읽어 sink 로 보내고 offset 을 전진시킨다. 일시 오류는 예외로 올린다."""
        try:
            st = os.stat(path)
        except FileNotFoundError:
            self.state.prune([k for k in self.state.files if k != path])
            return False
        ent = self.state.get(path)
        offset = int(ent["offset"]) if ent else 0
        if ent is not None and self.state.needs_reset(path, st):
            log.info("[capture] 파일 교체·축소 감지, 0 부터 다시 읽음: %s", path)
            offset = 0

        new_offset = offset
        if st.st_size > offset and per_record:
            new_offset = self._process_per_record(path, offset, st)
        elif st.st_size > offset:
            new_offset, lines = read_new_lines_bin(path, offset, self.max_read_bytes)
            records = extract_turn_records(lines)
            for i in range(0, len(records), self.batch_max_records):
                self._account(self.sink(records[i:i + self.batch_max_records]), path)
        # 여기까지 예외가 없었다 - 전진·저장.
        self.state.update(path, new_offset, st)
        if new_offset != offset:
            self._hot[path] = now
            if new_offset < st.st_size and st.st_size - new_offset >= self.max_read_bytes:
                # 한 번에 다 못 읽었다. 바로 이어서 읽는다.
                with self._lock:
                    self._dirty.add(path)
                self._wake.set()
        return True

    # ── 한 주기 ─────────────────────────────────────────────────

    def _needs_work(self, path: str, size: int, mtime_ns: int) -> bool:
        ent = self.state.get(path)
        if ent is None:
            return True
        return int(ent.get("size", -1)) != size or int(ent.get("mtime", -1)) != mtime_ns

    def _full_scan(self, now: float) -> None:
        entries: List[TranscriptFile] = scan_transcripts(self.claude_home)
        self.last_scan_at = time.time()
        wall = time.time()
        if self.state.needs_bootstrap:
            self.state.bootstrap(entries)
            self.state.save(force=True)
            self._last_save = now
            for e in entries:
                if wall - e.mtime_ns / 1e9 < self.hot_window_secs:
                    self._hot[str(e.path)] = now
            return
        self.state.prune(str(e.path) for e in entries)
        with self._lock:
            for e in entries:
                p = str(e.path)
                if self._needs_work(p, e.size, e.mtime_ns):
                    self._dirty.add(p)
                if wall - e.mtime_ns / 1e9 < self.hot_window_secs:
                    self._hot.setdefault(p, now)

    def _poll_hot(self, now: float) -> None:
        for p in list(self._hot):
            if now - self._hot[p] > self.hot_window_secs:
                del self._hot[p]
                continue
            try:
                st = os.stat(p)
            except OSError:
                self._hot.pop(p, None)
                continue
            if self._needs_work(p, st.st_size, st.st_mtime_ns) or self.state.needs_reset(p, st):
                with self._lock:
                    self._dirty.add(p)

    def poll_once(self, force_full: bool = False) -> bool:
        """한 주기. 실패가 하나도 없으면 True. (스레드 없이 테스트에서도 부른다.)"""
        now = self._clock()
        liveness.mark_run(LIVENESS_NAME)
        errors: List[str] = []
        try:
            self._ensure_observer()
            if force_full or now >= self._next_full:
                self._full_scan(now)
                self._next_full = now + self.full_scan_secs
            if now >= self._next_hot:
                self._poll_hot(now)
                self._next_hot = now + self.poll_secs
        except Exception as exc:
            log.warning("[capture] 스캔 오류: %s", exc)
            errors.append("scan: %s" % exc)

        with self._lock:
            todo = sorted(self._dirty)
            self._dirty.clear()
        for p in todo:
            bo = self._backoff.get(p)
            if bo is not None and now < bo[1]:
                with self._lock:
                    self._dirty.add(p)  # 백오프가 끝나면 다시 시도
                continue
            same = self._same_offset.get(p)
            per_record = same is not None and same[1] >= _POISON_AFTER
            try:
                self._process_file(p, now, per_record=per_record)
                self._backoff.pop(p, None)
                self._same_offset.pop(p, None)
            except Exception as exc:
                n = (bo[0] if bo else 0) + 1
                delay = min(_MAX_BACKOFF, float(2 ** n))
                self._backoff[p] = (n, now + delay, bo[2] if bo else now)
                ent = self.state.get(p)
                off = int(ent["offset"]) if ent else 0
                self._same_offset[p] = (off, same[1] + 1 if same and same[0] == off else 1)
                with self._lock:
                    self._dirty.add(p)
                log.warning("[capture] %s 처리 실패(%d회, %.0f초 뒤 재시도): %s", p, n, delay, exc)
                errors.append("%s: %s" % (Path(p).name, exc))

        try:
            if self.state.dirty and (not self._last_save or now - self._last_save >= _SAVE_MIN_INTERVAL):
                self.state.save()
                self._last_save = now
        except Exception as exc:
            log.warning("[capture] 상태 저장 실패: %s", exc)
            errors.append("state: %s" % exc)

        oldest = max((now - bo[2] for bo in self._backoff.values()), default=0.0)
        stuck = oldest > self.stale_after_secs
        liveness.set_detail(
            LIVENESS_NAME,
            failing_files=len(self._backoff),
            oldest_failure_age=round(oldest, 1),
            poison_skipped=self.poison_skipped,
            mode=self.mode,
            tracked_files=self.state.tracked(),
            pending_bytes=self.state.pending_bytes(),
            last_scan_at=self.last_scan_at,
            saved=self.saved,
            duplicate=self.duplicate,
            skipped_permanent=self.skipped_permanent,
            backoff_files=len(self._backoff),
        )
        if errors:
            liveness.mark_failure(LIVENESS_NAME, "; ".join(errors)[:300])
        elif stuck:
            # 백오프 중이라 이번 주기엔 새 오류가 없어도, 오래 못 나아간 파일이 있으면 성공이 아니다.
            liveness.mark_failure(
                LIVENESS_NAME, "%d개 파일이 %.0f초째 처리 실패 중" % (len(self._backoff), oldest))
        else:
            liveness.mark_success(LIVENESS_NAME)
        liveness.maybe_warn(LIVENESS_NAME, log)
        return not errors

    # ── 스레드 ──────────────────────────────────────────────────

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:  # 루프는 절대 죽지 않는다
                log.warning("[capture] 루프 오류: %s", exc)
                liveness.mark_failure(LIVENESS_NAME, exc)
            woke = self._wake.wait(self.poll_secs)
            self._wake.clear()
            if woke and not self._stop.is_set():
                self._stop.wait(0.2)  # 연속 이벤트를 묶는다

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="transcript-tailer")
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        obs, self._observer = self._observer, None
        if obs is not None:
            try:
                obs.stop()
                obs.join(timeout)
            except Exception as exc:
                log.warning("[capture] observer 정지 실패: %s", exc)
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
        try:
            self.state.save()
        except Exception as exc:
            log.warning("[capture] 종료 시 상태 저장 실패: %s", exc)

    def status(self) -> Dict[str, Any]:
        return liveness.snapshot(LIVENESS_NAME) or {}

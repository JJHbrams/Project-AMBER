"""백그라운드 루프의 생존 신호를 메모리에만 두는 레지스트리.

루프가 조용히 멈추면(예외 삼킴, 스레드 사망, 정체) 아무도 모른다 — 캡처가 멈춘 채로
몇 시간 지나서야 누락이 발견된 사례가 반복됐다. 각 루프가 여기에 실행·성공·실패를
찍어 두면 /health 와 로그에서 "마지막 성공이 얼마 전인가" 를 바로 볼 수 있다.

설계 제약:
  * 디스크 IO 없음 — /health 가 이 모듈을 부르므로 snapshot() 은 메모리만 읽는다.
  * 스레드 안전 — 루프 스레드가 쓰고 HTTP 스레드가 읽는다.
  * stale 기준은 "마지막 성공 이후 경과"다. 성공한 적이 없으면 등록 시각부터 센다.

공개 API(다른 모듈이 의존하므로 시그니처를 유지할 것):
  register(name, stale_after)  mark_run(name)  mark_success(name)
  mark_failure(name, err)      snapshot(name=None)  maybe_warn(name, logger)
추가 도우미: set_detail(name, **kv), reset(name=None)
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional

_lock = threading.Lock()
_entries: "Dict[str, Dict[str, Any]]" = {}

# 시계는 테스트에서 바꿀 수 있게 모듈 속성으로 둔다.
_now = time.time

DEFAULT_REWARN_SECS = 6 * 3600


def _entry(name: str) -> "Dict[str, Any]":
    ent = _entries.get(name)
    if ent is None:
        ent = {
            "registered_at": _now(),
            "last_run_at": None,
            "last_success_at": None,
            "last_error": None,
            "consecutive_failures": 0,
            "stale_after": None,
            "detail": {},
            # maybe_warn 상태
            "_stale_warned": False,
            "_last_warn_at": None,
        }
        _entries[name] = ent
    return ent


def register(name: str, stale_after: Optional[float] = None) -> None:
    """이름을 등록한다. 다시 부르면 stale_after 만 갱신하고 기록은 유지한다."""
    with _lock:
        ent = _entry(name)
        ent["stale_after"] = float(stale_after) if stale_after else None


def mark_run(name: str) -> None:
    with _lock:
        _entry(name)["last_run_at"] = _now()


def mark_success(name: str) -> None:
    with _lock:
        ent = _entry(name)
        now = _now()
        ent["last_run_at"] = now
        ent["last_success_at"] = now
        ent["last_error"] = None
        ent["consecutive_failures"] = 0


def set_last_success_age(name: str, age_seconds: float) -> None:
    """프로세스 밖에 저장된 마지막 성공 시각을 반영한다(나이로 받는다).

    성공 기록이 없으면 나이를 등록 시각부터 재서, 재시작이 잦으면 몇 달 묵은 정체도
    stale 기준(예: 24시간)에 닿지 못하고 경고가 영영 안 나온다."""
    with _lock:
        _entry(name)["last_success_at"] = _now() - max(0.0, float(age_seconds))


def mark_failure(name: str, err: Any = "") -> None:
    with _lock:
        ent = _entry(name)
        ent["last_run_at"] = _now()
        ent["consecutive_failures"] = int(ent["consecutive_failures"]) + 1
        ent["last_error"] = str(err)[:300]


def set_detail(name: str, **kv: Any) -> None:
    """snapshot 의 detail 에 얹을 부가 값(모드, 추적 파일 수 등)."""
    with _lock:
        _entry(name)["detail"].update(kv)


def reset(name: Optional[str] = None) -> None:
    with _lock:
        if name is None:
            _entries.clear()
        else:
            _entries.pop(name, None)


def _view(name: str, ent: "Dict[str, Any]", now: float) -> "Dict[str, Any]":
    ref = ent["last_success_at"] if ent["last_success_at"] is not None else ent["registered_at"]
    age = max(0.0, now - ref)
    stale_after = ent["stale_after"]
    last_run = ent["last_run_at"]
    return {
        "name": name,
        "last_run_at": last_run,
        "last_success_at": ent["last_success_at"],
        "last_error": ent["last_error"],
        "consecutive_failures": ent["consecutive_failures"],
        "stale_after": stale_after,
        "age_seconds": round(age, 1),
        "run_age_seconds": round(now - last_run, 1) if last_run is not None else None,
        "stale": bool(stale_after is not None and age > stale_after),
        "detail": dict(ent["detail"]),
    }


def snapshot(name: Optional[str] = None) -> Any:
    """name 이 있으면 그 항목 dict(없으면 None), 없으면 {이름: dict} 전체. 디스크 IO 없음."""
    with _lock:
        now = _now()
        if name is not None:
            ent = _entries.get(name)
            return _view(name, ent, now) if ent is not None else None
        return {n: _view(n, e, now) for n, e in _entries.items()}


def maybe_warn(
    name: str,
    logger: Optional[logging.Logger] = None,
    rewarn_secs: float = DEFAULT_REWARN_SECS,
) -> Optional[str]:
    """stale 진입 때 WARNING 1회, rewarn_secs 마다 재경고, 회복 때 INFO 1회.

    돌려주는 값: "warned" | "rewarned" | "recovered" | None(아무것도 안 함).
    """
    log = logger or logging.getLogger(__name__)
    with _lock:
        ent = _entries.get(name)
        if ent is None:
            return None
        now = _now()
        view = _view(name, ent, now)
        if view["stale"]:
            last = ent["_last_warn_at"]
            if not ent["_stale_warned"]:
                ent["_stale_warned"] = True
                ent["_last_warn_at"] = now
                action = "warned"
            elif last is not None and now - last >= rewarn_secs:
                ent["_last_warn_at"] = now
                action = "rewarned"
            else:
                return None
        else:
            if ent["_stale_warned"]:
                ent["_stale_warned"] = False
                ent["_last_warn_at"] = None
                action = "recovered"
            else:
                return None
    if action == "recovered":
        log.info("[liveness] %s 회복: 최근 성공 %.0f초 전", name, view["age_seconds"])
    else:
        log.warning(
            "[liveness] %s 정체: 마지막 성공 %.0f초 전(기준 %.0f초), 연속 실패 %d, 마지막 오류=%s",
            name, view["age_seconds"], view["stale_after"] or 0.0,
            view["consecutive_failures"], view["last_error"],
        )
    return action

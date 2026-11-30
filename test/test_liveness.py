"""liveness 레지스트리: stale 전환 경고는 1회, 회복은 INFO, snapshot 은 디스크 IO 없음."""

import builtins
import logging
import os

import pytest

from core.observability import liveness


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    liveness.reset()
    c = _Clock()
    monkeypatch.setattr(liveness, "_now", c)
    yield c
    liveness.reset()


def _msgs(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level and "[liveness]" in r.getMessage()]


def test_fresh_entry_is_not_stale(clock):
    liveness.register("job", 60)
    liveness.mark_success("job")
    clock.t += 30
    snap = liveness.snapshot("job")
    assert snap["stale"] is False
    assert snap["age_seconds"] == 30.0
    assert snap["consecutive_failures"] == 0


def test_never_succeeded_counts_from_registration(clock):
    liveness.register("job", 60)
    clock.t += 61
    assert liveness.snapshot("job")["stale"] is True


def test_stale_warns_once_then_rewarns_then_recovers(clock, caplog):
    log = logging.getLogger("test.liveness")
    liveness.register("job", 60)
    liveness.mark_success("job")
    caplog.set_level(logging.DEBUG, logger="test.liveness")

    assert liveness.maybe_warn("job", log) is None  # 아직 정상
    clock.t += 61
    assert liveness.maybe_warn("job", log, rewarn_secs=3600) == "warned"
    assert liveness.maybe_warn("job", log, rewarn_secs=3600) is None
    clock.t += 100
    assert liveness.maybe_warn("job", log, rewarn_secs=3600) is None
    assert len(_msgs(caplog, logging.WARNING)) == 1

    clock.t += 3600
    assert liveness.maybe_warn("job", log, rewarn_secs=3600) == "rewarned"
    assert len(_msgs(caplog, logging.WARNING)) == 2

    liveness.mark_success("job")
    assert liveness.maybe_warn("job", log) == "recovered"
    assert len(_msgs(caplog, logging.INFO)) == 1
    assert liveness.maybe_warn("job", log) is None  # 회복 로그도 1회


def test_failures_accumulate_and_success_clears(clock):
    liveness.register("job", 60)
    liveness.mark_failure("job", "boom")
    liveness.mark_failure("job", "boom2")
    snap = liveness.snapshot("job")
    assert snap["consecutive_failures"] == 2
    assert snap["last_error"] == "boom2"
    liveness.mark_success("job")
    snap = liveness.snapshot("job")
    assert snap["consecutive_failures"] == 0
    assert snap["last_error"] is None


def test_unknown_name_snapshot_and_warn(clock):
    assert liveness.snapshot("nope") is None
    assert liveness.maybe_warn("nope", logging.getLogger("x")) is None
    liveness.register("a", 1)
    assert set(liveness.snapshot()) == {"a"}


def test_snapshot_does_no_disk_io(clock, monkeypatch):
    liveness.register("job", 60)
    liveness.mark_success("job")
    liveness.set_detail("job", mode="polling")

    def _boom(*a, **k):
        raise AssertionError("disk io in snapshot")

    monkeypatch.setattr(builtins, "open", _boom)
    monkeypatch.setattr(os, "stat", _boom)
    monkeypatch.setattr(os, "scandir", _boom)
    snap = liveness.snapshot("job")
    assert snap["detail"] == {"mode": "polling"}
    assert liveness.snapshot()["job"]["name"] == "job"


def test_persisted_old_success_warns_right_after_restart(clock, caplog):
    # 재시작 직후: 프로세스 안 성공은 없지만 저장된 마지막 성공은 73일 전.
    liveness.register("sync", 86400)
    liveness.set_last_success_age("sync", 73 * 86400)
    with caplog.at_level(logging.WARNING):
        assert liveness.maybe_warn("sync", logging.getLogger("t")) == "warned"
    assert liveness.snapshot("sync")["stale"] is True
    assert _msgs(caplog, logging.WARNING)


def test_persisted_fresh_success_recovers(clock, caplog):
    liveness.register("sync", 86400)
    liveness.set_last_success_age("sync", 73 * 86400)
    liveness.maybe_warn("sync", logging.getLogger("t"))
    liveness.set_last_success_age("sync", 5)
    with caplog.at_level(logging.INFO):
        assert liveness.maybe_warn("sync", logging.getLogger("t")) == "recovered"
    assert liveness.snapshot("sync")["age_seconds"] == 5.0

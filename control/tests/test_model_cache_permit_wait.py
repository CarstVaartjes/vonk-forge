import threading
from types import SimpleNamespace
from typing import cast

import pytest

from vonk_control.model_cache import split_transfer
from vonk_control.model_cache.artifacts import ArtifactSpec
from vonk_control.model_cache.download import DownloadMixin
from vonk_control.model_cache.errors import ModelCacheStorageUnknown
from vonk_control.model_cache.split_transfer import SplitTransferMixin
from vonk_control.model_cache.streams import PermitActivity, StreamGovernor


class _FastEvent(threading.Event):
    def wait(self, timeout: float | None = None) -> bool:
        return super().wait(None if timeout is None else 0.002)


def _wait_until(predicate) -> None:
    for _ in range(2000):
        if predicate():
            return
        threading.Event().wait(0.001)
    raise AssertionError("condition never became true")


class _Clock:
    """Reads 5 s later each call: the 120 s deadline passes within a few ticks."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 5.0
        return self.now


def _cache(monkeypatch, governor):
    monkeypatch.setattr(
        split_transfer,
        "threading",
        SimpleNamespace(Event=_FastEvent, Thread=threading.Thread),
    )
    clock = _Clock()
    monkeypatch.setattr(split_transfer, "time", SimpleNamespace(monotonic=clock))
    cache = SimpleNamespace(
        _clock=clock,
        _streams=governor,
        _closed=threading.Event(),
        _stops={},
        _checkpoint_artifact=lambda *a, **k: None,
    )
    cache._transfer_stop = lambda op: cache._stops.setdefault(op, threading.Event())
    return cache


def _sampler(cache, activity, op):
    spec = cast("ArtifactSpec", SimpleNamespace(expected_bytes=10))
    return SplitTransferMixin._sample_transfer(
        cast("SplitTransferMixin", cache), spec, "d", op, 0, 0, activity
    )


def test_waiting_for_a_stream_permit_is_not_source_silence(monkeypatch) -> None:
    governor = StreamGovernor(1)
    cache = _cache(monkeypatch, governor)
    stop = cache._transfer_stop("second")
    activity = PermitActivity()
    gate = DownloadMixin._stream_gate(cast("DownloadMixin", cache), "second", activity)
    first = governor.stream(lambda: False)
    first.__enter__()
    done = threading.Event()

    def second_range_worker(observe) -> None:
        with gate():
            observe(10)  # all bytes in: ends the deadline
            done.set()

    with _sampler(cache, activity, "second") as observe:
        worker = threading.Thread(target=second_range_worker, args=(observe,))
        worker.start()
        _wait_until(lambda: activity.queued_only)
        # Queued across more than two fake 120 s budgets: still not stopped.
        _wait_until(lambda: cache._clock.now > 300.0 or stop.is_set())
        assert not stop.is_set()
        assert not done.is_set()
        first.__exit__(None, None, None)
        worker.join(2)
    assert done.is_set()
    assert not stop.is_set()


def test_silence_while_holding_a_permit_still_expires(monkeypatch) -> None:
    governor = StreamGovernor(1)
    cache = _cache(monkeypatch, governor)
    activity = PermitActivity()
    gate = DownloadMixin._stream_gate(cast("DownloadMixin", cache), "op", activity)
    holding = governor.stream(lambda: False, activity)
    holding.__enter__()
    waiter_stop = cache._transfer_stop("op")
    waiter = threading.Thread(target=lambda: _enter(gate), daemon=True)
    waiter.start()
    _wait_until(lambda: activity._waiting == 1)
    assert not activity.queued_only  # a permit is held: waiting does not renew
    try:
        with (
            pytest.raises(ModelCacheStorageUnknown, match="progress deadline expired"),
            _sampler(cache, activity, "op"),
        ):
            assert waiter_stop.wait(2)
    finally:
        waiter_stop.set()
        holding.__exit__(None, None, None)
        waiter.join(2)


def _enter(gate) -> None:
    try:
        with gate():
            pass
    except InterruptedError:
        pass

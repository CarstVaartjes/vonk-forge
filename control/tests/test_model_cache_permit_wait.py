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


class _Clock:
    """Reads 5 s later each call: the 120 s deadline passes within a few ticks."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 5.0
        return self.now


def test_waiting_for_a_stream_permit_is_not_source_silence(monkeypatch) -> None:
    monkeypatch.setattr(
        split_transfer,
        "threading",
        SimpleNamespace(Event=_FastEvent, Thread=threading.Thread),
    )
    monkeypatch.setattr(split_transfer, "time", SimpleNamespace(monotonic=_Clock()))
    governor = StreamGovernor(1)
    cache = SimpleNamespace(
        _streams=governor,
        _closed=threading.Event(),
        _stops={},
        _checkpoint_artifact=lambda *a, **k: None,
    )
    cache._transfer_stop = lambda op: cache._stops.setdefault(op, threading.Event())
    stop = cache._transfer_stop("second")
    activity = PermitActivity()
    gate = DownloadMixin._stream_gate(cast("DownloadMixin", cache), "second", activity)
    first_holds_permit = governor.stream(lambda: False)
    first_holds_permit.__enter__()
    spec = SimpleNamespace(expected_bytes=10)
    got_permit = threading.Event()

    def second_range_worker() -> None:
        with gate():
            got_permit.set()

    worker = threading.Thread(target=second_range_worker)
    sampler = SplitTransferMixin._sample_transfer(
        cast("SplitTransferMixin", cache),
        cast("ArtifactSpec", spec),
        "d",
        "second",
        0,
        0,
        activity,
    )
    with sampler:
        worker.start()
        # Far past the 120 s idle budget on the fake clock, still queued.
        assert not got_permit.wait(0.1)
        assert not stop.is_set()
        first_holds_permit.__exit__(None, None, None)
        assert got_permit.wait(2)
        worker.join(2)
    assert not stop.is_set()


def test_silence_while_holding_a_permit_still_expires(monkeypatch) -> None:
    monkeypatch.setattr(
        split_transfer,
        "threading",
        SimpleNamespace(Event=_FastEvent, Thread=threading.Thread),
    )
    monkeypatch.setattr(split_transfer, "time", SimpleNamespace(monotonic=_Clock()))
    cache = SimpleNamespace(
        _closed=threading.Event(),
        _stops={},
        _checkpoint_artifact=lambda *a, **k: None,
    )
    cache._transfer_stop = lambda op: cache._stops.setdefault(op, threading.Event())
    activity = PermitActivity()
    governor = StreamGovernor(1)
    holding = governor.stream(lambda: False, activity)
    holding.__enter__()
    spec = SimpleNamespace(expected_bytes=10)
    sampler = SplitTransferMixin._sample_transfer(
        cast("SplitTransferMixin", cache),
        cast("ArtifactSpec", spec),
        "d",
        "op",
        0,
        0,
        activity,
    )
    with (
        pytest.raises(ModelCacheStorageUnknown, match="progress deadline expired"),
        sampler,
    ):
        assert cache._transfer_stop("op").wait(2)
    holding.__exit__(None, None, None)

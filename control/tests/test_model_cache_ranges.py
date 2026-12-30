import json
import os
import threading
import time
from contextlib import contextmanager
from threading import Event, Semaphore

import httpx2
import pytest

from vonk_control.model_cache.ranges import (
    download_ranges,
    range_partial_bytes,
)
from vonk_control.model_cache.slow_connections import (
    SLOW_FLOOR_BYTES_PER_SECOND,
    SlowConnectionWindow,
)

from .insert_collision_support import Rendezvous
from .test_model_cache_recovery_support import observe_unknown


def response(start, end, total, content, status=206, content_range=None):
    return httpx2.Response(
        status,
        content=content,
        headers={"content-range": content_range or f"bytes {start}-{end}/{total}"},
        request=httpx2.Request("GET", "https://example.com/model"),
    )


class _AfterPeers(httpx2.SyncByteStream):
    """A range body that flows only once every peer is streaming too."""

    def __init__(self, barrier, content):
        self.barrier = barrier
        self.content = content

    def __iter__(self):
        self.barrier.wait()  # Fails if the actual transfers serialize.
        yield self.content


def test_parallel_ranges_assemble_and_reuse_contiguous_prefix(tmp_path):
    target = tmp_path / "model.part"
    data = bytes(range(100))
    target.write_bytes(data[:10])
    barrier = Rendezvous(4)
    requests = []
    progress = []

    def open_range(start, end):
        requests.append((start, end))
        return httpx2.Response(
            206,
            stream=_AfterPeers(barrier, data[start : end + 1]),
            headers={"content-range": f"bytes {start}-{end}/{len(data)}"},
            request=httpx2.Request("GET", "https://example.com/model"),
        )

    assert download_ranges(target, len(data), open_range, Event(), progress.append)
    assert target.read_bytes() == data
    assert sorted(requests) == [(10, 24), (25, 49), (50, 74), (75, 99)]
    assert progress == sorted(progress)
    assert progress[-1] == len(data)
    assert list(tmp_path.iterdir()) == [target]


def test_ignored_ranges_preserve_sequential_partial(tmp_path):
    target = tmp_path / "model.part"
    target.write_bytes(b"abc")
    requests = []

    def ignored(start, end):
        requests.append((start, end))
        return response(start, end, 100, b"x" * 100, 200)

    assert not download_ranges(target, 100, ignored, Event(), lambda value: None)
    assert target.read_bytes() == b"abc"
    assert list(tmp_path.iterdir()) == [target]
    assert len(requests) == 1  # the first answer ignored the range: no peer asks


def test_opens_after_the_first_accepted_range_run_concurrently(tmp_path):
    """The probe serializes only the first open: once a range answer is
    accepted, every peer opens at once (not one after another)."""

    target = tmp_path / "model.part"
    data = bytes(range(100))
    peers = Rendezvous(3)
    opened = []

    def open_range(start, end):
        opened.append(start)
        if len(opened) == 1:
            time.sleep(0.2)  # the probe: every peer queues behind it
        else:
            peers.wait()  # fails if the peers' opens serialize
        return response(start, end, len(data), data[start : end + 1])

    assert download_ranges(target, len(data), open_range, Event(), lambda value: None)
    assert target.read_bytes() == data
    assert len(opened) == 4


def test_a_stop_during_the_probe_opens_no_peer(tmp_path):
    """A cancel, supersede or shutdown that lands while the probe is in
    flight: its peers, queued behind it, never open the provider."""

    target = tmp_path / "model.part"
    data = bytes(range(100))
    stop = Event()
    opened = []

    def open_range(start, end):
        opened.append(start)
        if len(opened) == 1:
            time.sleep(0.2)  # the probe: every peer queues behind it
            stop.set()
        return response(start, end, len(data), data[start : end + 1])

    with observe_unknown():
        observed = download_ranges(
            target, len(data), open_range, stop, lambda value: None
        )
        assert not observed
    assert len(opened) == 1


class _Refused(Exception):
    """A provider's typed refusal (a rate limit, a quota, a gone source)."""


@contextmanager
def _one_stream_at_a_time(gate):
    with gate:
        yield


@pytest.mark.parametrize("gated", [False, True], ids=["ungated", "one-stream"])
def test_a_refused_range_always_raises_the_refusal_not_a_peer_interruption(
    tmp_path, gated
):
    """Stress: one worker's provider refusal is the error raised, every time.

    Its peers stop with InterruptedError because of that refusal; whichever
    finishes first, the caller must see the refusal, since only the refusal
    routes to the provider's typed wait. A refusal before any range answered
    costs one request: the peers never open the provider.
    """

    data = bytes(range(64))
    gate = Semaphore(1)
    for iteration in range(300):
        target = tmp_path / f"model-{iteration}.part"
        refused_start = (iteration % 4) * 16
        opened = []

        def open_range(start, end, refused_start=refused_start, opened=opened):
            opened.append(start)
            if start == refused_start:
                raise _Refused("the provider asked to wait")
            time.sleep(0.001)  # a peer is still in flight when the refusal lands
            return response(start, end, len(data), data[start : end + 1])

        with pytest.raises(_Refused):
            download_ranges(
                target,
                len(data),
                open_range,
                Event(),
                lambda value: None,
                stream_gate=(lambda: _one_stream_at_a_time(gate)) if gated else None,
            )
        if opened[0] == refused_start:
            assert opened == [refused_start]  # the peers never asked


@pytest.mark.parametrize(
    ("header", "body"),
    [
        ("bytes 1-9/10", b"0123456789"),
        ("bytes 0-9/11", b"0123456789"),
        ("nonsense", b"0123456789"),
        ("bytes 0-9/10", b"01234567890"),
    ],
)
def test_rejects_incorrect_range_without_publishing(tmp_path, header, body):
    target = tmp_path / "model.part"
    with observe_unknown():
        observed = download_ranges(
            target,
            10,
            lambda start, end: response(start, end, 10, body, content_range=header),
            Event(),
            lambda value: None,
            workers=1,
        )
        assert not observed
    assert not target.exists()
    assert download_ranges(
        target,
        10,
        lambda start, end: response(start, end, 10, b"0123456789"),
        Event(),
        lambda value: None,
        workers=1,
    )
    assert target.read_bytes() == b"0123456789"


def test_truncated_response_resumes_its_valid_prefix(tmp_path):
    target = tmp_path / "model.part"
    data = b"0123456789"
    assert not download_ranges(
        target,
        10,
        lambda start, end: response(start, end, 10, data[start : start + 3]),
        Event(),
        lambda value: None,
        workers=1,
    )
    assert range_partial_bytes(target, 10, workers=1) == 9
    requested = []

    def resume(start, end):
        requested.append((start, end))
        return response(start, end, 10, data[start : end + 1])

    assert download_ranges(target, 10, resume, Event(), lambda value: None, workers=1)
    assert requested == [(9, 9)]
    assert target.read_bytes() == b"0123456789"


def test_interruption_keeps_received_ranges_for_resume(tmp_path):
    target = tmp_path / "model.part"
    data = b"a" * (3 * 1024 * 1024)
    stop = Event()

    class Chunks(httpx2.SyncByteStream):
        def __iter__(self):
            for offset in range(0, len(data), 1024 * 1024):
                yield data[offset : offset + 1024 * 1024]

    def streaming(start, end):
        return httpx2.Response(
            206,
            stream=Chunks(),
            headers={"content-range": f"bytes {start}-{end}/{len(data)}"},
            request=httpx2.Request("GET", "https://example.com/model"),
        )

    def progress(count):
        if count:
            stop.set()

    with observe_unknown():
        observed = download_ranges(
            target,
            len(data),
            streaming,
            stop,
            progress,
            workers=1,
        )
        assert not observed
    received = range_partial_bytes(target, len(data), workers=1)
    assert received == 1024 * 1024
    assert target.stat().st_size == 1024 * 1024
    stop.clear()
    assert download_ranges(
        target,
        len(data),
        lambda s, e: response(s, e, len(data), data[s : e + 1]),
        stop,
        lambda value: None,
        workers=1,
    )
    assert target.read_bytes() == data


def test_oversize_after_complete_prefix_cannot_be_reused(tmp_path):
    target = tmp_path / "model.part"
    size = 1024 * 1024
    with observe_unknown():
        observed = download_ranges(
            target,
            size,
            lambda s, e: response(s, e, size, b"a" * (size + 1)),
            Event(),
            lambda value: None,
            workers=1,
        )
        assert not observed
    assert range_partial_bytes(target, size, workers=1) == 0
    assert not target.exists()
    assert download_ranges(
        target,
        size,
        lambda s, e: response(s, e, size, b"a" * size),
        Event(),
        lambda value: None,
        workers=1,
    )
    assert target.read_bytes() == b"a" * size


def test_precancelled_download_never_opens_http(tmp_path):
    stop = Event()
    stop.set()

    def unexpected(start, end):
        raise AssertionError("cancelled transfer opened HTTP")

    with observe_unknown():
        observed = download_ranges(
            tmp_path / "model.part", 100, unexpected, stop, lambda value: None
        )
        assert not observed
    stop.clear()
    assert download_ranges(
        tmp_path / "model.part",
        100,
        lambda s, e: response(s, e, 100, b"a" * (e - s + 1)),
        stop,
        lambda value: None,
    )


@pytest.mark.parametrize("name", ["model.part", "model.part.ranges.json"])
def test_symlink_cache_paths_cannot_touch_external_file(tmp_path, name):
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    (tmp_path / name).symlink_to(outside)
    assert range_partial_bytes(tmp_path / "model.part", 100) == 0
    assert download_ranges(
        tmp_path / "model.part",
        100,
        lambda s, e: response(s, e, 100, b"a" * (e - s + 1)),
        Event(),
        lambda value: None,
    )
    assert outside.read_bytes() == b"keep"
    assert (tmp_path / "model.part").read_bytes() == b"a" * 100


@pytest.mark.parametrize("resume_prefix", [0, 3 * 1024 * 1024 // 2])
def test_resumed_range_peak_growth_fits_one_object_reservation(
    tmp_path, monkeypatch, resume_prefix
):

    data = bytes(range(256)) * (2 * 1024 * 1024 // 256)
    target = tmp_path / "model.part"
    target.write_bytes(data[:resume_prefix])
    observed_peak = []
    real_pwrite = os.pwrite

    def pwrite(fd, buff, offset):
        written = real_pwrite(fd, buff, offset)
        observed_peak.append(
            sum(path.stat().st_size for path in tmp_path.iterdir() if path.is_file())
        )
        return written

    monkeypatch.setattr(os, "pwrite", pwrite)
    assert download_ranges(
        target,
        len(data),
        lambda start, end: response(start, end, len(data), data[start : end + 1]),
        Event(),
        lambda value: None,
    )
    assert target.read_bytes() == data
    assert observed_peak
    # Direct writes need at most one object of growth plus the tiny sidecar.
    assert max(observed_peak) <= len(data) + 1024
    assert list(tmp_path.iterdir()) == [target]


def test_completed_ranges_resume_without_refetching_after_a_range_failure(tmp_path):
    target = tmp_path / "model.part"
    data = bytes(range(40))
    first = []
    completed_bytes = [0]
    two_done = threading.Event()

    def on_progress(delta: int) -> None:
        completed_bytes[0] += delta
        if completed_bytes[0] >= 20:
            two_done.set()

    def failing(start, end):
        first.append(start)
        if start in {20, 30}:
            assert two_done.wait(5)
            raise _Refused("provider refused")
        return response(start, end, len(data), data[start : end + 1])

    with observe_unknown():
        assert not download_ranges(
            target, len(data), failing, Event(), on_progress, workers=4
        )
    assert {0, 10}.issubset(set(first))
    requested = []

    def resume(start, end):
        requested.append(start)
        return response(start, end, len(data), data[start : end + 1])

    assert download_ranges(
        target, len(data), resume, Event(), lambda _: None, workers=4
    )
    assert target.read_bytes() == data
    assert 0 not in requested
    assert 10 not in requested


def test_damaged_range_sidecar_is_discarded_and_refetched(tmp_path):
    target = tmp_path / "model.part"
    target.write_bytes(b"stale")
    target.with_name(f"{target.name}.ranges.json").write_text("{not json")
    requested = []

    def fetch(start, end):
        requested.append((start, end))
        return response(start, end, 10, b"0123456789"[start : end + 1])

    assert download_ranges(target, 10, fetch, Event(), lambda count: None, workers=1)
    assert requested == [(0, 9)]
    assert target.read_bytes() == b"0123456789"


def test_range_sidecar_does_not_trust_an_absent_target(tmp_path):
    target = tmp_path / "model.part"
    target.with_name(f"{target.name}.ranges.json").write_text(
        json.dumps(
            {
                "version": 1,
                "expected_bytes": 10,
                "workers": 1,
                "ranges": [{"start": 0, "end": 9, "bytes": 10}],
            }
        )
    )
    requested = []

    def fetch(start, end):
        requested.append((start, end))
        return response(start, end, 10, b"0123456789"[start : end + 1])

    assert download_ranges(target, 10, fetch, Event(), lambda count: None, workers=1)
    assert requested == [(0, 9)]
    assert target.read_bytes() == b"0123456789"


class _ThreadClock:
    """A fake monotonic clock per range thread: each body advances its own."""

    def __init__(self):
        self._local = threading.local()

    def __call__(self):
        return getattr(self._local, "now", 0.0)

    def advance(self, seconds):
        self._local.now = self() + seconds


class _Paced(httpx2.SyncByteStream):
    """A body that sends `chunk` bytes per `seconds` of its thread's clock."""

    def __init__(self, content, chunk, seconds, clock):
        self.content, self.chunk, self.seconds = content, chunk, seconds
        self.clock = clock

    def __iter__(self):
        for offset in range(0, len(self.content), self.chunk):
            self.clock.advance(self.seconds)
            yield self.content[offset : offset + self.chunk]


def _paced(start, end, data, chunk, seconds, clock):
    return httpx2.Response(
        206,
        stream=_Paced(data[start : end + 1], chunk, seconds, clock),
        headers={"content-range": f"bytes {start}-{end}/{len(data)}"},
        request=httpx2.Request("GET", "https://example.com/model"),
    )


def test_a_reentered_trickling_tail_reopens_and_resumes_its_range(tmp_path):
    """The incident's state: after a re-entry the other segments are complete
    on disk and only the tail streams. A connection that stays under the
    floor for a window is closed and the range resumes from its retained
    bytes on a fresh one, without the sequential fallback."""

    target = tmp_path / "model.part"
    segment = 256 * 1024
    data = bytes(range(256)) * (4 * segment // 256)
    tail = 3 * segment
    target.write_bytes(data[:tail])
    ranges = []
    for start in range(0, len(data), segment):
        end = min(start + segment, len(data)) - 1
        ranges.append(
            {
                "start": start,
                "end": end,
                "bytes": end - start + 1 if start < tail else 0,
            }
        )
    target.with_name(f"{target.name}.ranges.json").write_text(
        json.dumps(
            {
                "version": 1,
                "expected_bytes": len(data),
                "workers": 4,
                "ranges": ranges,
            }
        )
    )
    clock = _ThreadClock()
    opened = []

    def open_range(start, end):
        opened.append(start)
        if len(opened) == 1:  # a trickle: 1 KiB/s
            return _paced(start, end, data, 1024, 1.0, clock)
        return _paced(start, end, data, 64 * 1024, 0.01, clock)

    assert download_ranges(
        target, len(data), open_range, Event(), lambda count: None, clock=clock
    )
    assert target.read_bytes() == data
    assert len(opened) == 2
    assert opened[0] == tail < opened[1] < len(data)  # resumed, not restarted


def test_connections_at_or_above_the_floor_are_never_reopened():
    """A healthy connection, however much slower than its peers, is kept."""

    now = [0.0]
    window = SlowConnectionWindow(lambda: now[0], "range")
    for _ in range(2000):  # 1000 s at the floor
        now[0] += 0.5
        assert not window.slow(SLOW_FLOOR_BYTES_PER_SECOND // 2, 0)


def test_uniformly_slow_connections_reopen_at_most_once_per_doubled_window(
    tmp_path,
):
    """When every connection is below the floor the range still completes;
    each reopen that does not help doubles its window (30, 60, 120, 240 s),
    so churn stays bounded without an attempt cap."""

    target = tmp_path / "model.part"
    data = bytes(range(256)) * (300 * 1024 // 256)
    clock = _ThreadClock()
    opened = []

    def open_range(start, end):
        opened.append(start)
        return _paced(start, end, data, 1024, 1.0, clock)  # 1 KiB/s each

    assert download_ranges(
        target,
        len(data),
        open_range,
        Event(),
        lambda count: None,
        workers=1,
        clock=clock,
    )
    assert target.read_bytes() == data
    # Each window starts at a connection's first byte: 31, +61, +121 KiB.
    assert opened == [0, 31 * 1024, 92 * 1024, 213 * 1024]

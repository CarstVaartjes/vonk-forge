"""Resumable bounded HTTP ranges for one immutable model-cache object.

The caller owns HTTP authentication, retry policy, identity, and final publication.
An ignored Range returns False so the caller can use its sequential downloader.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager, nullcontext
from enum import StrEnum
from pathlib import Path
from threading import Event, Lock

import httpx2

from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.outcome import UnknownOutcomeError

_LOGGER = logging.getLogger(__name__)

#: A connection's rate is judged over this window of its own bytes; a reopen
#: that lands on another slow connection doubles the window (up to the
#: ceiling), and a healthy window resets it. This bounds churn without an
#: attempt count: the range keeps moving bytes either way.
_SLOW_WINDOW_SECONDS = 30.0
_SLOW_WINDOW_CEILING_SECONDS = 480.0
#: Slow means under a quarter of the reference rate (the file's other
#: connections, or this range's own best window when it is alone)...
_SLOW_FRACTION = 0.25
#: ...and only while that reference proves fast connections exist: when every
#: connection is slow, a fresh one would be no better, so nothing reopens.
_SLOW_REFERENCE_MIN_BYTES_PER_SECOND = 1024 * 1024
#: A connection that finished faster than this still yields a finite rate.
_MIN_RATE_SECONDS = 0.1


class RangeReopen(StrEnum):
    """Why a range closed its connection and resumed on a fresh one."""

    SLOW_CONNECTION = "reopened slow connection"


class RangeResponseError(ValueError):
    """A range response does not describe the requested object bytes."""


class RangeTruncatedError(UnknownOutcomeError, httpx2.RemoteProtocolError):
    """A valid range ended early; retry may resume its retained prefix."""


class _RangeIgnored(Exception):
    pass


class _SlowConnection(Exception):
    """This range's connection is alive but far slower than fresh ones."""


def _reset_symlink(path: Path) -> None:
    # Remove only the managed link, never follow it into user data.
    if path.is_symlink():
        path.unlink()


def _segments(target: Path, expected_bytes: int, workers: int):
    if expected_bytes <= 0 or workers <= 0:
        raise ValueError("expected_bytes and workers must be positive")
    width = (expected_bytes + workers - 1) // workers
    for start in range(0, expected_bytes, width):
        end = min(start + width, expected_bytes) - 1
        yield start, end, target.with_name(f"{target.name}.range-{start}-{end}")


def range_partial_bytes(target: Path, expected_bytes: int, *, workers: int = 4) -> int:
    """Count reusable bytes, without counting the contiguous prefix twice."""
    prefix = (
        min(target.stat().st_size, expected_bytes)
        if not target.is_symlink() and target.is_file()
        else 0
    )
    return sum(
        max(
            min(path.stat().st_size, end - start + 1)
            if not path.is_symlink() and path.is_file()
            else 0,
            0,
            min(prefix, end + 1) - start,
        )
        for start, end, path in _segments(target, expected_bytes, workers)
    )


def cleanup_ranges(target: Path, expected_bytes: int, *, workers: int = 4) -> None:
    for _, _, path in _segments(target, expected_bytes, workers):
        path.unlink(missing_ok=True)
    target.with_name(f"{target.name}.range-assembly").unlink(missing_ok=True)


def download_ranges(
    target: Path,
    expected_bytes: int,
    open_range: Callable[[int, int], httpx2.Response],
    stop_event: Event,
    on_progress: Callable[[int], None],
    *,
    workers: int = 4,
    stream_gate: Callable[[], AbstractContextManager[object]] | None = None,
    on_bytes: Callable[[int], None] | None = None,
    on_assembled_bytes: Callable[[bytes], None] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Complete target atomically, or return False for sequential fallback.

    Responses must be streaming and are always closed here. Progress is an
    absolute byte count and the callback is serialized across range threads.
    Interrupted/truncated transfers retain valid segment prefixes for retry.
    Assembly temporarily needs space for another full object alongside segments.
    The caller must serialize attempts for this target and use stable workers.
    on_assembled_bytes lets ingress hash the ordered bytes in this same read.
    Until one range answer is accepted, opens go one at a time, so a refusal
    (rate limit, quota, gone, ignored range) costs one request; the first real
    failure is the one raised, never a peer's resulting interruption.
    A connection far slower than the file's others (a degraded CDN path) is
    closed and its range resumes on a fresh one; such a reopen is not a
    truncation and never spends the sequential-fallback budget.
    """
    segments = list(_segments(target, expected_bytes, workers))
    _reset_symlink(target)
    for _, _, path in segments:
        _reset_symlink(path)
    _reset_symlink(target.with_name(f"{target.name}.range-assembly"))
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and target.stat().st_size > expected_bytes:
        target.unlink()
    counts: dict[int, int] = {}
    # Reuse any existing sequential prefix without changing its fallback file.
    for start, end, path in segments:
        size = path.stat().st_size if path.exists() else 0
        if size > end - start + 1:
            path.unlink()
            size = 0
        prefix = min(target.stat().st_size, end + 1) if target.exists() else 0
        available = max(0, prefix - start)
        if available > size:
            with target.open("rb") as source, path.open("ab") as output:
                source.seek(start + size)
                remaining = available - size
                while remaining:
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        # Local prefix loss is a miss. Fetch this segment again.
                        output.truncate(size)
                        available = size
                        break
                    output.write(chunk)
                    remaining -= len(chunk)
            size = available
        counts[start] = size
    lock = Lock()
    abort = Event()
    fallback = Event()
    # Until one range answer proves the provider serves this request, opens go
    # one at a time: a refusal (rate limit, quota, gone) costs one request and
    # stops the peers before the next one can open.
    probe = Lock()
    proven = Event()
    failure: Exception | None = None
    # Latest measured rate per range (kept after it finishes, so a lone tail
    # still has the file's reference), each range's own best window, and its
    # current judging window.
    rates: dict[int, float] = {}
    best: dict[int, float] = {}
    windows: dict[int, float] = {}

    def interrupted() -> bool:
        return stop_event.is_set() or abort.is_set()

    def fail(error: Exception) -> None:
        # The first real failure is the one raised: a peer's InterruptedError
        # (it stopped because of this abort) never replaces it.
        nonlocal failure
        with lock:
            if failure is None:
                failure = error
        abort.set()

    def transfer(start: int, end: int, path: Path) -> None:
        if interrupted():
            raise InterruptedError("range transfer interrupted")
        # Three observations bound a short-body retry. Backoff holds neither
        # the stream permit nor a connection; every attempt resumes bytes that
        # the preceding response flushed durably.
        for pause in (0.0, 0.05, 0.1):
            if stop_event.wait(pause) or interrupted():
                raise InterruptedError("range transfer interrupted")
            try:
                _transfer_connections(start, end, path)
                return
            except RangeTruncatedError:
                continue
        # The sequential downloader is already the request's bounded fallback.
        # Retained range prefixes remain reusable on a later range observation.
        fallback.set()

    def _transfer_connections(start: int, end: int, path: Path) -> None:
        # A slow-connection reopen keeps this truncation attempt: it moved
        # bytes, and its judging window grows while reopens do not help.
        slow = True
        while slow and not interrupted():
            offset = start + counts[start]
            if offset > end:
                return
            try:
                with stream_gate() if stream_gate is not None else nullcontext():
                    _transfer_body(start, end, path, offset)
                slow = False
            except _SlowConnection:
                continue
        if slow:  # stopped between a slow connection and its reopen
            raise InterruptedError("range transfer interrupted")

    def _judge(start: int, end: int, offset: int, rate: float) -> None:
        # Raises _SlowConnection when this window says a fresh connection wins.
        with lock:
            own_best = best.get(start, 0.0)
            rates[start] = rate
            best[start] = max(own_best, rate)
            peers = [value for key, value in rates.items() if key != start]
            reference = sum(peers) / len(peers) if peers else own_best
            window = windows.get(start, _SLOW_WINDOW_SECONDS)
            if (
                reference < _SLOW_REFERENCE_MIN_BYTES_PER_SECOND
                or rate >= _SLOW_FRACTION * reference
            ):
                windows[start] = _SLOW_WINDOW_SECONDS
                return
            windows[start] = min(2 * window, _SLOW_WINDOW_CEILING_SECONDS)
        _LOGGER.info(
            "model download %s: range %d-%d at %.0f KB/s, reference %.0f KB/s; "
            "resuming at byte %d",
            RangeReopen.SLOW_CONNECTION,
            start,
            end,
            rate / 1e3,
            reference / 1e3,
            offset,
        )
        raise _SlowConnection

    def _open(offset: int, end: int) -> httpx2.Response:
        if not proven.is_set():
            with probe:
                if not proven.is_set():  # else a peer's answer was accepted
                    if interrupted():
                        raise InterruptedError("range transfer interrupted")
                    try:
                        response = _open_checked(offset, end)
                    except _RangeIgnored:
                        abort.set()  # before the probe frees: no peer opens
                        raise
                    except Exception as exc:
                        fail(exc)  # before the probe frees: no peer opens
                        raise
                    proven.set()
                    return response
        if interrupted():  # stopped or failed while the probe was in flight
            raise InterruptedError("range transfer interrupted")
        return _open_checked(offset, end)

    def _open_checked(offset: int, end: int) -> httpx2.Response:
        response = open_range(offset, end)
        try:
            if response.status_code == 200:
                raise _RangeIgnored
            response.raise_for_status()
            match = re.fullmatch(
                r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", "")
            )
            if (
                response.status_code != 206
                or match is None
                or tuple(map(int, match.groups())) != (offset, end, expected_bytes)
            ):
                raise RangeResponseError(
                    "response Content-Range does not match requested bytes"
                )
            if (
                response.headers.get("content-encoding", "identity").lower()
                != "identity"
            ):
                raise RangeResponseError(
                    "range response must use identity content encoding"
                )
        except BaseException:
            response.close()
            raise
        return response

    def _transfer_body(start: int, end: int, path: Path, offset: int) -> None:
        response = _open(offset, end)
        invalid_body = False
        opened = clock()
        window_started: float | None = None
        window_bytes = 0
        try:
            remaining = end - offset + 1
            with path.open("ab") as output:
                try:
                    for chunk in response.iter_bytes():
                        if interrupted():
                            raise InterruptedError("range transfer interrupted")
                        if len(chunk) > remaining:
                            invalid_body = True
                            raise RangeResponseError(
                                "range response exceeds requested bytes"
                            )
                        output.write(chunk)
                        remaining -= len(chunk)
                        if on_bytes is not None:
                            on_bytes(len(chunk))
                        now = clock()
                        with lock:
                            counts[start] += len(chunk)
                            if not remaining:
                                # A finished range keeps its rate as the
                                # file's reference for a slower tail.
                                rates[start] = (end - offset + 1) / max(
                                    now - opened, _MIN_RATE_SECONDS
                                )
                            on_progress(sum(counts.values()))
                        # The window starts at the first byte, so connection
                        # setup never counts against a connection.
                        if window_started is None:
                            window_started = now
                            continue
                        window_bytes += len(chunk)
                        elapsed = now - window_started
                        if remaining and elapsed >= windows.get(
                            start, _SLOW_WINDOW_SECONDS
                        ):
                            _judge(
                                start,
                                end,
                                start + counts[start],
                                window_bytes / elapsed,
                            )
                            window_started, window_bytes = now, 0
                    if remaining:
                        raise RangeTruncatedError(
                            "range response ended before requested bytes arrived",
                            reason=WaitReason.OBSERVATION_UNAVAILABLE,
                        )
                finally:
                    output.flush()
                    os.fsync(output.fileno())
        finally:
            response.close()
            if invalid_body:
                path.unlink(missing_ok=True)

    on_progress(sum(counts.values()))
    ignored = False
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="model-range"
    ) as pool:
        futures = [pool.submit(transfer, *segment) for segment in segments]
        for future in as_completed(futures):
            try:
                future.result()
            except _RangeIgnored:
                ignored = True
                abort.set()
            except Exception as exc:  # noqa: BLE001 - cancel peers, then re-raise the original failure
                fail(exc)
    if ignored:
        cleanup_ranges(target, expected_bytes, workers=workers)
        return False
    if failure is not None:
        raise failure
    if stop_event.is_set():
        raise InterruptedError("range transfer interrupted")
    if fallback.is_set():
        return False
    assembly = target.with_name(f"{target.name}.range-assembly")
    try:
        with assembly.open("wb") as output:
            for start, end, path in segments:
                if not path.is_file() or path.stat().st_size != end - start + 1:
                    path.unlink(missing_ok=True)
                    return False
                with path.open("rb") as source:
                    while chunk := source.read(1024 * 1024):
                        if stop_event.is_set():
                            raise InterruptedError("range assembly interrupted")
                        output.write(chunk)
                        if on_assembled_bytes is not None:
                            on_assembled_bytes(chunk)
            output.flush()
            os.fsync(output.fileno())
        assembly.replace(target)
    finally:
        assembly.unlink(missing_ok=True)
    cleanup_ranges(target, expected_bytes, workers=workers)
    return True

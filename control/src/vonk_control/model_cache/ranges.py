"""Resumable bounded HTTP ranges for one immutable model-cache object.

The caller owns HTTP authentication, retry policy, identity, and final publication.
An ignored Range returns False so the caller can use its sequential downloader.

Ranges are written directly into the one partial target at their byte offsets.
A small sidecar records which bytes of each range are durable, so a restarted
attempt reuses completed ranges without an assembly copy. Completed bytes are
hashed sequentially in order before the caller publishes the object.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager, nullcontext, suppress
from pathlib import Path
from threading import Event, Lock

import httpx2

from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_control.model_cache.slow_connections import SlowConnectionWindow


class RangeResponseError(ValueError):
    """A range response does not describe the requested object bytes."""


class RangeTruncatedError(UnknownOutcomeError, httpx2.RemoteProtocolError):
    """A valid range ended early; retry may resume its retained prefix."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value


class _RangeIgnored(Exception):
    pass


class _SlowConnection(Exception):
    """This range's connection stayed under the slow floor for a window."""


_RANGES_VERSION = 1
_RANGES_SUFFIX = ".ranges.json"
_READ_CHUNK = 1024 * 1024


def _reset_symlink(path: Path) -> None:
    # Remove only the managed link, never follow it into user data.
    if path.is_symlink():
        path.unlink()


def _metadata_path(target: Path) -> Path:
    return target.with_name(f"{target.name}{_RANGES_SUFFIX}")


def _segments(target: Path, expected_bytes: int, workers: int):
    del target
    if expected_bytes <= 0 or workers <= 0:
        raise ValueError("expected_bytes and workers must be positive")
    width = (expected_bytes + workers - 1) // workers
    for start in range(0, expected_bytes, width):
        yield start, min(start + width, expected_bytes) - 1


def _bounds(expected_bytes: int, workers: int) -> list[tuple[int, int]]:
    return list(_segments(Path(), expected_bytes, workers))


def _empty_counts(bounds: list[tuple[int, int]]) -> dict[int, int]:
    return {start: 0 for start, _end in bounds}


def _prefix_overlap(bounds: list[tuple[int, int]], prefix: int) -> dict[int, int]:
    return {start: max(0, min(prefix, end + 1) - start) for start, end in bounds}


def _contiguous_prefix(bounds: list[tuple[int, int]], counts: dict[int, int]) -> int:
    total = 0
    for start, end in bounds:
        if start != total:
            break
        length = end - start + 1
        count = max(0, min(counts.get(start, 0), length))
        total += count
        if count < length:
            break
    return total


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _read_metadata(
    target: Path, expected_bytes: int, workers: int, bounds: list[tuple[int, int]]
) -> tuple[bool, dict[int, int] | None]:
    """Return whether a sidecar exists and its counts when compatible.

    A present but unreadable, malformed or differently partitioned sidecar
    yields ``None`` so the caller discards the mixed target instead of reading
    it as a contiguous sequential prefix.
    """
    path = _metadata_path(target)
    try:
        path.lstat()
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    if path.is_symlink() or not path.is_file():
        return True, None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as source:
            raw = source.read(1024 * 1024 + 1)
    except OSError:
        return True, None
    if len(raw) > 1024 * 1024:
        return True, None
    try:
        document = json.loads(raw)
    except ValueError:
        return True, None
    if (
        not isinstance(document, dict)
        or document.get("version") != _RANGES_VERSION
        or document.get("expected_bytes") != expected_bytes
        or document.get("workers") != workers
    ):
        return True, None
    ranges = document.get("ranges")
    if not isinstance(ranges, list) or len(ranges) != len(bounds):
        return True, None
    counts: dict[int, int] = {}
    for item, (start, end) in zip(ranges, bounds, strict=True):
        if not isinstance(item, dict):
            return True, None
        length = end - start + 1
        value = item.get("bytes")
        if (
            item.get("start") != start
            or item.get("end") != end
            or not isinstance(value, int)
            or isinstance(value, bool)
            or not 0 <= value <= length
        ):
            return True, None
        counts[start] = value
    return True, counts


def _write_metadata(
    target: Path,
    expected_bytes: int,
    workers: int,
    bounds: list[tuple[int, int]],
    counts: dict[int, int],
) -> None:
    document = {
        "version": _RANGES_VERSION,
        "expected_bytes": expected_bytes,
        "workers": workers,
        "ranges": [
            {"start": start, "end": end, "bytes": counts.get(start, 0)}
            for start, end in bounds
        ],
    }
    payload = json.dumps(document, separators=(",", ":")).encode("ascii")
    target.parent.mkdir(parents=True, exist_ok=True)
    path = _metadata_path(target)
    _reset_symlink(path)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.{_RANGES_SUFFIX}.",
        suffix=".tmp",
        dir=target.parent,
    )
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        Path(temporary).replace(path)
        _fsync_directory(target.parent)
    except BaseException:
        with suppress(OSError):
            Path(temporary).unlink()
        raise


def _remove_metadata(target: Path) -> None:
    path = _metadata_path(target)
    with suppress(OSError):
        path.unlink(missing_ok=True)


def _target_size(target: Path) -> int:
    try:
        if target.is_symlink() or not target.is_file():
            return 0
        return target.stat().st_size
    except OSError:
        return 0


def range_partial_bytes(target: Path, expected_bytes: int, *, workers: int = 4) -> int:
    """Count reusable bytes, without counting the contiguous prefix twice."""
    bounds = _bounds(expected_bytes, workers)
    if target.is_symlink():
        return 0
    present, counts = _read_metadata(target, expected_bytes, workers, bounds)
    size = _target_size(target)
    if present:
        if counts is None or size <= 0 or size > expected_bytes:
            return 0
        return sum(
            max(0, min(counts.get(start, 0), size - start)) for start, _end in bounds
        )
    return min(size, expected_bytes)


def has_range_metadata(target: Path) -> bool:
    """Whether a parallel-range sidecar exists beside ``target``."""
    return _metadata_path(target).exists()


def _restore_sequential(
    target: Path,
    bounds: list[tuple[int, int]],
    counts: dict[int, int],
) -> None:
    """Leave a contiguous sequential prefix in target and remove range metadata."""
    _reset_symlink(target)
    prefix = _contiguous_prefix(bounds, counts)
    size = _target_size(target)
    prefix = min(prefix, size)
    if prefix <= 0:
        if target.is_file() and not target.is_symlink():
            target.unlink(missing_ok=True)
    elif target.stat().st_size != prefix:
        with target.open("r+b") as output:
            output.truncate(prefix)
            output.flush()
            os.fsync(output.fileno())
    _remove_metadata(target)


def cleanup_ranges(target: Path, expected_bytes: int, *, workers: int = 4) -> None:
    bounds = _bounds(expected_bytes, workers)
    present, counts = _read_metadata(target, expected_bytes, workers, bounds)
    if not present:
        _remove_metadata(target)
        return
    if counts is None:
        _reset_symlink(target)
        if target.is_file():
            target.unlink(missing_ok=True)
        _remove_metadata(target)
        return
    _restore_sequential(target, bounds, counts)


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
    Interrupted/truncated transfers retain per-range durable bytes in a small
    sidecar for retry, while the target itself receives every range directly at
    its offset. Once every range is complete the target is hashed sequentially
    in order and left in place for the caller to publish atomically.
    The caller must serialize attempts for this target and use stable workers.
    on_assembled_bytes lets ingress hash the ordered bytes in this same read.
    Until one range answer is accepted, opens go one at a time, so a refusal
    (rate limit, quota, gone, ignored range) costs one request; the first real
    failure is the one raised, never a peer's resulting interruption.
    A connection that stays under the slow floor for a whole window (a
    degraded CDN path) is closed and its range resumes on a fresh one under
    the same stream permit; such a reopen is not a truncation and never spends
    the sequential-fallback budget.
    """
    bounds = _bounds(expected_bytes, workers)
    target.parent.mkdir(parents=True, exist_ok=True)
    _reset_symlink(target)
    if target.exists() and _target_size(target) > expected_bytes:
        target.unlink()
    metadata_present, loaded = _read_metadata(target, expected_bytes, workers, bounds)
    if metadata_present and loaded is None:
        # A malformed or differently partitioned range target is not a
        # contiguous sequential prefix: discard it rather than misread holes.
        _remove_metadata(target)
        if target.is_file() and not target.is_symlink():
            target.unlink(missing_ok=True)
        loaded = None
    if loaded is not None:
        counts = dict(loaded)
        size = _target_size(target)
        clamped = False
        if size <= 0 or size > expected_bytes:
            counts = _empty_counts(bounds)
            clamped = True
        else:
            for start, _end in bounds:
                available = max(0, min(counts.get(start, 0), size - start))
                clamped = clamped or available != counts[start]
                counts[start] = available
        metadata_ready = not clamped
    else:
        prefix = min(_target_size(target), expected_bytes)
        counts = _prefix_overlap(bounds, prefix)
        metadata_ready = False
    durable_counts = dict(counts)
    lock = Lock()
    abort = Event()
    fallback = Event()
    # Until one range answer proves the provider serves this request, opens go
    # one at a time: a refusal (rate limit, quota, gone) costs one request and
    # stops the peers before the next one can open.
    probe = Lock()
    proven = Event()
    failure: Exception | None = None

    def persist() -> None:
        with lock:
            _write_metadata(target, expected_bytes, workers, bounds, durable_counts)

    def ensure_metadata() -> None:
        nonlocal metadata_ready
        with lock:
            if not metadata_ready:
                _write_metadata(target, expected_bytes, workers, bounds, durable_counts)
                metadata_ready = True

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

    def transfer(start: int, end: int) -> None:
        if interrupted():
            raise InterruptedError("range transfer interrupted")
        # Three observations bound a short-body retry. Backoff holds neither
        # the stream permit nor a connection; every attempt resumes bytes that
        # the preceding response flushed durably.
        window = SlowConnectionWindow(clock, f"range {start}-{end}")
        for pause in (0.0, 0.05, 0.1):
            if stop_event.wait(pause) or interrupted():
                raise InterruptedError("range transfer interrupted")
            try:
                _transfer_connections(start, end, window)
                return
            except RangeTruncatedError:
                continue
        # The sequential downloader is already the request's bounded fallback.
        # Retained range prefixes remain reusable on a later range observation.
        fallback.set()

    def _transfer_connections(
        start: int, end: int, window: SlowConnectionWindow
    ) -> None:
        # A slow-connection reopen keeps this truncation attempt and the
        # stream permit: it moved bytes, so it never re-queues behind peers.
        with stream_gate() if stream_gate is not None else nullcontext():
            slow = True
            while slow and not interrupted():
                offset = start + counts[start]
                if offset > end:
                    return
                try:
                    _transfer_body(start, end, offset, window)
                    slow = False
                except _SlowConnection:
                    continue
        if slow:  # stopped between a slow connection and its reopen
            raise InterruptedError("range transfer interrupted")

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

    def _pwrite_all(descriptor: int, chunk: bytes, position: int) -> None:
        view = memoryview(chunk)
        while view:
            written = os.pwrite(descriptor, view, position)
            if written <= 0:
                raise OSError("short write to range target")
            view = view[written:]
            position += written

    def _transfer_body(
        start: int, end: int, offset: int, window: SlowConnectionWindow
    ) -> None:
        response = _open(offset, end)
        invalid_body = False
        window.opened()
        try:
            remaining = end - offset + 1
            descriptor = os.open(
                target,
                os.O_RDWR
                | os.O_CREAT
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0),
                0o666,
            )
            try:
                try:
                    for chunk in response.iter_bytes():
                        if interrupted():
                            raise InterruptedError("range transfer interrupted")
                        if len(chunk) > remaining:
                            invalid_body = True
                            with lock:
                                counts[start] = 0
                                durable_counts[start] = 0
                            raise RangeResponseError(
                                "range response exceeds requested bytes"
                            )
                        ensure_metadata()
                        position = start + counts[start]
                        _pwrite_all(descriptor, chunk, position)
                        remaining -= len(chunk)
                        if on_bytes is not None:
                            on_bytes(len(chunk))
                        with lock:
                            counts[start] += len(chunk)
                            on_progress(sum(counts.values()))
                        if remaining and window.slow(len(chunk), end - remaining + 1):
                            raise _SlowConnection
                    if remaining:
                        raise RangeTruncatedError(
                            "range response ended before requested bytes arrived",
                            reason=WaitReason.OBSERVATION_UNAVAILABLE,
                        )
                finally:
                    os.fsync(descriptor)
                    if not invalid_body:
                        with lock:
                            durable_counts[start] = counts[start]
            finally:
                os.close(descriptor)
        except BaseException:
            if invalid_body:
                with lock:
                    counts[start] = 0
                    durable_counts[start] = 0
            with suppress(OSError):
                persist()
            raise
        else:
            persist()
        finally:
            response.close()

    on_progress(sum(counts.values()))
    ignored = False
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="model-range"
    ) as pool:
        futures = [pool.submit(transfer, *segment) for segment in bounds]
        for future in as_completed(futures):
            try:
                future.result()
            except _RangeIgnored:
                ignored = True
                abort.set()
            except Exception as exc:  # noqa: BLE001 - cancel peers, then re-raise the original failure
                fail(exc)
    if ignored:
        _restore_sequential(target, bounds, counts)
        return False
    if failure is not None:
        if sum(counts.values()) == 0:
            _restore_sequential(target, bounds, counts)
        raise failure
    if stop_event.is_set():
        raise InterruptedError("range transfer interrupted")
    if fallback.is_set():
        _restore_sequential(target, bounds, counts)
        return False
    if (
        any(counts.get(start, 0) != end - start + 1 for start, end in bounds)
        or _target_size(target) != expected_bytes
    ):
        _restore_sequential(target, bounds, counts)
        return False
    try:
        with target.open("rb") as source:
            while chunk := source.read(_READ_CHUNK):
                if stop_event.is_set():
                    raise InterruptedError("range assembly interrupted")
                if on_assembled_bytes is not None:
                    on_assembled_bytes(chunk)
    except BaseException:
        _reset_symlink(target)
        raise
    _remove_metadata(target)
    return True

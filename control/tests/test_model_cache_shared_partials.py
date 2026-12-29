"""One object partial is shared by every model set that needs its bytes."""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4

import httpx2
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control.model_cache import constants as mc_constants
from vonk_control.model_cache.ranges import _bounds, _write_metadata
from vonk_control.model_cache.service import ModelCacheService

from .model_cache_support import _artifact, _download

_HALF_MEBIBYTE = 512 * 1024


def test_a_partial_is_shared_and_resumed_between_two_set_downloads(
    cache: tuple[ModelCacheService, sessionmaker[Session]],
    tmp_path: Path,
    monkeypatch,
) -> None:
    service, _sessions = cache
    payload = b"s" * (2 * 1024 * 1024 + 5)
    digest = hashlib.sha256(payload).hexdigest()
    first_artifact = _artifact(
        tmp_path,
        payload,
        artifact_id="weights",
        path="weights.bin",
        model_content_sha256="a" * 64,
    )
    first = _download(
        service,
        [first_artifact],
        model_content_sha256="a" * 64,
        request_key=str(uuid4()),
        interrupt_after_bytes=_HALF_MEBIBYTE,
    )
    assert first.state == LifecycleState.BACKOFF
    first_set = str(first.artifact_set_sha256)
    partial = service._partial_path(digest)
    retained = partial.stat().st_size
    assert retained > 0

    second_artifact = _artifact(
        tmp_path,
        payload,
        artifact_id="other",
        path="other.bin",
        model_content_sha256="b" * 64,
    )
    second = service.start_download(
        actor="test",
        request_key=str(uuid4()),
        model_content_sha256="b" * 64,
        artifacts=[second_artifact],
    )
    second_set = str(second.artifact_set_sha256)
    assert second_set != first_set
    # The second set's operation sees the first set's retained bytes and resumes
    # from them in the same object-keyed partial file.
    planned = service._start_transfer(second.id, force=False)
    assert planned is not None
    manifest, planned_set, _force, _transfer = planned
    assert planned_set == second_set
    spec = next(iter(manifest.artifacts))
    assert service._partial_bytes(planned_set, spec) == retained
    offsets: list[int] = []
    original = service._download_sequential

    def capture(spec, set_digest, part, offset, *args, **kwargs):
        offsets.append(offset)
        return original(spec, set_digest, part, offset, *args, **kwargs)

    monkeypatch.setattr(service, "_download_sequential", capture)
    service._run_download(second.id, force=False)
    assert service.get_operation(second.id).state == LifecycleState.SUCCEEDED
    assert offsets == [retained]
    assert service._object_path(digest).read_bytes() == payload
    assert not partial.exists()


def test_parallel_range_resume_through_download_artifact_preserves_non_prefix_ranges(
    cache: tuple[ModelCacheService, sessionmaker[Session]],
    monkeypatch,
) -> None:
    """Retrying `_download_artifact` must keep completed non-prefix ranges."""
    service, _sessions = cache
    payload = bytes((index * 31) % 251 for index in range(16 * 1024))
    digest = hashlib.sha256(payload).hexdigest()
    monkeypatch.setattr(mc_constants, "_PARALLEL_RANGE_MIN_BYTES", 4096)
    monkeypatch.setattr(mc_constants, "_PARALLEL_RANGE_WORKERS", 4)

    # Seed partial with range 1..3 completed and range 0 at 0 bytes.
    partial = service._partial_path(digest)
    partial.parent.mkdir(parents=True, exist_ok=True)
    bounds = _bounds(len(payload), 4)
    counts = {start: 0 for start, _end in bounds}
    with partial.open("wb") as handle:
        handle.truncate(len(payload))
        for start, end in bounds[1:]:
            handle.seek(start)
            handle.write(payload[start : end + 1])
            counts[start] = end - start + 1
    _write_metadata(partial, len(payload), 4, bounds, counts)

    requested_ranges: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        header = request.headers.get("range", "")
        requested_ranges.append(header)
        assert header.startswith("bytes=")
        lo, hi = (int(part) for part in header.removeprefix("bytes=").split("-"))
        body = payload[lo : hi + 1]
        return httpx2.Response(
            206,
            content=body,
            headers={
                "content-range": f"bytes {lo}-{hi}/{len(payload)}",
                "content-length": str(len(body)),
            },
        )

    client = httpx2.Client(transport=httpx2.MockTransport(handler))
    monkeypatch.setattr(service, "_http", client)
    try:
        op = service.start_download(
            actor="test",
            request_key=str(uuid4()),
            model_content_sha256="c" * 64,
            artifacts=[
                {
                    "id": "weights",
                    "kind": "http.file",
                    "path": "weights.bin",
                    "source": "https://example.test/weights.bin",
                    "revision": "1" * 40,
                    "sha256": digest,
                    "download_bytes": len(payload),
                    "roles": ["worker"],
                }
            ],
        )
        service._run_download(op.id, force=False)
        assert service.get_operation(op.id).state == LifecycleState.SUCCEEDED
        # Only range 0 was fetched; ranges 1..3 were preserved and not re-downloaded.
        assert requested_ranges == [f"bytes={bounds[0][0]}-{bounds[0][1]}"]
        assert service._object_path(digest).read_bytes() == payload
        assert not partial.exists()
    finally:
        client.close()


def test_concurrent_object_writer_lock_prevents_second_set_from_clobbering_partial(
    cache: tuple[ModelCacheService, sessionmaker[Session]],
    tmp_path: Path,
) -> None:
    """While set A holds the object lock, set B defers cleanly instead of clobbering."""
    service, _sessions = cache
    payload = b"z" * 4096
    digest = hashlib.sha256(payload).hexdigest()
    artifact = _artifact(
        tmp_path,
        payload,
        artifact_id="shared",
        path="shared.bin",
        model_content_sha256="d" * 64,
    )
    second = service.start_download(
        actor="test",
        request_key=str(uuid4()),
        model_content_sha256="d" * 64,
        artifacts=[artifact],
    )
    with service._model_storage_lock(digest):
        service._run_download(second.id, force=False)
        assert service.get_operation(second.id).state == LifecycleState.QUEUED
    service._run_download(second.id, force=False)
    assert service.get_operation(second.id).state == LifecycleState.SUCCEEDED
    assert service._object_path(digest).read_bytes() == payload

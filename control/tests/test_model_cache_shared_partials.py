"""One object partial is shared by every model set that needs its bytes."""

from __future__ import annotations

import hashlib
from pathlib import Path
from uuid import uuid4

from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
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
    partial = service._partial_path(first_set, digest)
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

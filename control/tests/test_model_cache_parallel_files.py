"""Model cache: one model's files transfer concurrently within the stream bound."""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import httpx2
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.reason_codes.model_cache import ModelCacheFailureCode
from vonk_control.model_cache.service import ModelCacheService
from vonk_control.model_primitives import Base

from .insert_collision_support import Rendezvous
from .model_cache_support import _download


def _artifact(index: str, data: bytes) -> dict[str, object]:
    return {
        "id": f"weights-{index}",
        "path": f"weights-{index}.bin",
        "kind": "http.file",
        "source": f"https://example.test/weights-{index}",
        "revision": "a" * 40,
        "sha256": hashlib.sha256(data).hexdigest(),
        "download_bytes": len(data),
        "roles": ["model"],
        "model_content_sha256": "b" * 64,
    }


def _service(
    tmp_path: Path,
    handler,
    *,
    max_download_streams: int = 2,
) -> tuple[ModelCacheService, httpx2.Client]:
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'parallel-cache.sqlite'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    client = httpx2.Client(
        transport=httpx2.MockTransport(handler),
        follow_redirects=False,
    )
    service = ModelCacheService(
        sessions,
        tmp_path / "parallel-cache",
        free_fraction=0,
        max_download_streams=max_download_streams,
        fixture_sources=True,
        http_client=client,
    )
    return service, client


def _wait_until(predicate, *, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.005)


def test_files_of_one_model_download_overlap_within_the_stream_cap(
    tmp_path: Path,
) -> None:
    barrier = Rendezvous(2, timeout=30)
    lock = threading.Lock()
    peak_active = 0
    payloads = {
        "/weights-0": b"first file payload",
        "/weights-1": b"second file payload",
        "/weights-2": b"third file payload",
    }
    service_holder: list[ModelCacheService] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal peak_active
        path = request.url.path
        if path != "/weights-2":
            with lock:
                peak_active = max(
                    peak_active, service_holder[0]._streams.status().active
                )
            barrier.wait()
        return httpx2.Response(200, request=request, content=payloads[path])

    service, client = _service(tmp_path, handler, max_download_streams=2)
    service_holder.append(service)
    artifacts = [
        _artifact("0", b"first file payload"),
        _artifact("1", b"second file payload"),
        _artifact("2", b"third file payload"),
    ]
    try:
        operation = _download(
            service,
            artifacts,
            model_content_sha256="b" * 64,
            request_key="00000000-0000-4000-8000-000000003001",
        )
        assert operation.state == "succeeded", operation.last_error
        # Both files held a stream permit at the barrier, and the cap stayed 2.
        assert peak_active == 2
        for artifact in artifacts:
            digest = str(artifact["sha256"])
            assert service._object_is_available(
                digest, int(str(artifact["download_bytes"]))
            )
    finally:
        service.close()
        client.close()


def test_file_failure_waits_for_in_flight_sibling_and_cleans_up(
    tmp_path: Path,
) -> None:
    both_started = Rendezvous(2, timeout=30)
    release_sibling = threading.Event()
    bad = b"expected bad bytes"
    sibling = b"sibling bytes"

    def handler(request: httpx2.Request) -> httpx2.Response:
        both_started.wait()
        if request.url.path == "/weights-bad":
            return httpx2.Response(200, request=request, content=b"X" * len(bad))
        assert release_sibling.wait(30)
        return httpx2.Response(200, request=request, content=sibling)

    service, client = _service(tmp_path, handler, max_download_streams=2)
    artifacts = [_artifact("bad", bad), _artifact("sibling", sibling)]
    bad_digest = str(artifacts[0]["sha256"])
    sibling_digest = str(artifacts[1]["sha256"])
    try:
        operation = service.start_download(
            actor="test",
            request_key="00000000-0000-4000-8000-000000003002",
            model_content_sha256="b" * 64,
            artifacts=artifacts,
        )
        worker = threading.Thread(target=service.run_pending)
        worker.start()
        try:
            # The bad file settles while its sibling is still in flight: the
            # download must not finalize until that sibling has cleaned up.
            _wait_until(
                lambda: (
                    bad_digest not in service._active_digests
                    and sibling_digest in service._active_digests
                )
            )
            assert worker.is_alive()
            release_sibling.set()
            worker.join(timeout=30)
            assert not worker.is_alive()
        finally:
            release_sibling.set()
            worker.join(timeout=30)
        failed = service.get_operation(operation.id)
        assert failed.state == "queued", failed.last_error
        assert failed.failure is not None
        assert failed.failure["code"] == ModelCacheFailureCode.INTEGRITY_MISMATCH
        assert service._active_digests == {}
        assert not service._object_path(bad_digest).exists()
        assert service._object_is_available(sibling_digest, len(sibling))
        assert not list((service.root / "partials").rglob("*.part*"))
    finally:
        service.close()
        client.close()

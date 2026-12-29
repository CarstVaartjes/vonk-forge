"""The layered store keeps what the Controller names and reclaims the rest."""

from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_control.agent_api.common import (
    _open_upload_storage,
    _prepare_recipe_image_upload,
)
from vonk_control.image_store.collection import GRACE, ImageStoreCollector
from vonk_control.image_store.oci import StoredImage
from vonk_control.model_primitives import Base
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.fleet import AgentNode
from vonk_control.models.operations import ArtifactDistributionAssignment
from vonk_control.recipe_builds.service import RecipeBuildService
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_control.stored.json_values import write_guard_mode

from .recipe_builds_support import setup as recipe_build_setup
from .runtime_image_fixtures import place_test_image

NOW = datetime(2026, 10, 1, 12, tzinfo=UTC)
NODE = "spk_" + "1" * 32


@pytest.fixture
def system(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'controller.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as session:
        session.add(AgentNode(node_id=NODE, state="active", workload_intent_ordinal=1))
    storage = FilesystemRuntimeImageStorage(tmp_path / "artifacts")
    collector = ImageStoreCollector(
        sessions, tmp_path / "artifacts", clock=lambda: NOW, store=storage.layout
    )
    return sessions, storage, collector


def _age(*paths: Path) -> None:
    old = time.time() - GRACE.total_seconds() - 60
    for path in paths:
        os.utime(path, (old, old))


def _image(storage: FilesystemRuntimeImageStorage, address: str) -> set[Path]:
    place_test_image(storage, address, 1024)
    image = storage.layout.read(f"sha256:{address}")
    assert isinstance(image, StoredImage)
    return {storage.layout.blob_path(digest) for digest in image.blob_digests}


def _blobs(storage: FilesystemRuntimeImageStorage) -> set[Path]:
    return set((storage.layout.root / "blobs" / "sha256").iterdir())


def _build(sessions, address: str, *, state: str, updated_at: datetime) -> None:
    with write_guard_mode(strict=False), sessions.begin() as session:
        session.add(
            RecipeBuild(
                id=str(uuid.uuid4()),
                recipe_revision_id=str(uuid.uuid4()),
                builder_node_id=NODE,
                source_bundle_sha256="c" * 64,
                build_input_sha256="e" * 64,
                state=state,
                policy_report={},
                plan={},
                image_digest=f"sha256:{address}",
                oci_layout_sha256=address,
                image_bytes=1024,
                created_at=updated_at,
                updated_at=updated_at,
            )
        )


def test_a_retired_image_goes_and_a_published_one_keeps_its_shared_blobs(
    system,
) -> None:
    _sessions, storage, collector = system
    published = _image(storage, "a" * 64)
    (storage.root / f"{'a' * 64}.receipt.json").write_text("{}")
    retired = _image(storage, "b" * 64)
    _age(*_blobs(storage))

    result = collector.collect()

    assert result is not None
    # Both images share their config; the published image keeps it.
    assert _blobs(storage) == published
    assert result.blobs_removed == len(retired - published)
    assert result.bytes_reclaimed > 1024


def test_fresh_pulling_and_waiting_images_are_kept(system) -> None:
    sessions, storage, collector = system
    fresh = _image(storage, "1" * 64)
    pulling = _image(storage, "2" * 64)
    waiting = _image(storage, "3" * 64)
    forgotten = _image(storage, "4" * 64)
    _age(*(_blobs(storage) - fresh))
    with sessions.begin() as session:
        session.add(
            ArtifactDistributionAssignment(
                plan_digest="f" * 64,
                node_id=NODE,
                generation=1,
                expires_at=NOW + timedelta(hours=1),
                model_artifact_set_sha256="d" * 64,
                objects=[],
                oci_image_digest="sha256:" + "2" * 64,
                oci_image_config_digest="sha256:" + "9" * 64,
                oci_archive_sha256="2" * 64,
                state="active",
                created_at=NOW,
                updated_at=NOW,
            )
        )
    _build(sessions, "3" * 64, state="succeeded", updated_at=NOW - timedelta(hours=1))
    _build(sessions, "4" * 64, state="succeeded", updated_at=NOW - timedelta(days=3))

    assert collector.collect() is not None

    remaining = _blobs(storage)
    assert fresh | pulling | waiting <= remaining
    assert not (forgotten - fresh - pulling - waiting) & remaining


def test_a_busy_store_is_left_for_the_next_round(system) -> None:
    _sessions, storage, collector = system
    blobs = _image(storage, "b" * 64)
    _age(*blobs)

    with storage.layout._lock():
        assert collector.collect() is None
    assert _blobs(storage) == blobs


def test_an_upload_no_build_waits_on_is_reclaimed(system) -> None:
    sessions, storage, collector = system
    storage.root.mkdir(parents=True, exist_ok=True)
    waiting = storage.root / ("5" * 64)
    abandoned = storage.root / ("6" * 64)
    for upload in (waiting, abandoned):
        upload.write_bytes(b"docker archive")
    _age(waiting, abandoned)
    expired = storage.root / ("7" * 64)
    expired.write_bytes(b"docker archive")
    _age(expired)
    _build(sessions, "5" * 64, state="succeeded", updated_at=NOW - timedelta(hours=2))
    _build(sessions, "6" * 64, state="failed", updated_at=NOW - timedelta(days=3))
    # Succeeded more than 24 h ago and still not converted: dropped like any
    # cache loss; the build runs again on demand.
    _build(sessions, "7" * 64, state="succeeded", updated_at=NOW - timedelta(days=3))

    collector.collect()

    assert waiting.exists()
    assert not abandoned.exists()
    assert not expired.exists()


def test_an_abandoned_partial_upload_is_removed_and_a_locked_one_kept(system) -> None:
    _sessions, storage, collector = system
    cache = storage.root
    cache.mkdir(parents=True, exist_ok=True)
    # The real writer creates the partial and locks it; a killed writer's
    # lock is dropped by the kernel when its descriptor closes.
    killed, live, fresh = ("a" * 64, "b" * 64, "c" * 64)
    paths = {}
    for key in (killed, live, fresh):
        descriptor, paths[key] = _prepare_recipe_image_upload(cache, key)
        os.write(descriptor, b"partial docker archive")
        if key != live:
            os.close(descriptor)
    assert paths[killed].name == f".{killed}.upload"
    # Each key's publisher lock is a zero-byte sibling, left by a killed one.
    publish = {key: cache / f".{key}.publish" for key in (killed, live)}
    for lock in publish.values():
        os.close(_open_upload_storage(lock))
    held = _open_upload_storage(publish[live])
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    _age(paths[killed], paths[live], *publish.values())

    collector.collect()

    assert not paths[killed].exists()
    assert paths[live].exists()
    assert paths[fresh].exists()
    assert not publish[killed].exists()
    assert publish[live].exists()
    # A fresh upload of the removed key is admitted.
    descriptor, again = _prepare_recipe_image_upload(cache, killed)
    assert again.exists()
    os.close(descriptor)
    os.close(_open_upload_storage(publish[killed]))


def _damage_manifest(storage, address: str, how: str, monkeypatch) -> None:
    manifest = storage.layout.blob_path(f"sha256:{address}")
    original = manifest.read_bytes()
    if how == "truncated":
        manifest.write_bytes(original[: len(original) // 2])
    elif how == "garbage":
        manifest.write_bytes(b"\xff\x00 not json")
    elif how == "unknown-schema":
        manifest.write_bytes(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "mediaType": "application/vnd.oci.image.index.v1+json",
                    "manifests": [],
                }
            ).encode()
        )
    else:
        read_bytes = Path.read_bytes

        def denied(path: Path) -> bytes:
            if path == manifest:
                raise PermissionError(13, "Permission denied", str(path))
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", denied)


def test_an_unreadable_manifest_deletes_nothing_until_it_can_be_read(
    system, monkeypatch
) -> None:
    # A permission or I/O fault is not a verdict on the image: the published
    # image's manifest is the only record of which blobs it needs.
    _sessions, storage, collector = system
    published = _image(storage, "a" * 64)
    (storage.root / f"{'a' * 64}.receipt.json").write_text("{}")
    retired = _image(storage, "b" * 64)
    _age(*_blobs(storage))
    manifest = storage.layout.blob_path(f"sha256:{'a' * 64}")
    _damage_manifest(storage, "a" * 64, "permission-denied", monkeypatch)

    assert collector.collect() is None
    assert published | retired <= _blobs(storage)
    assert (storage.root / f"{'a' * 64}.receipt.json").exists()

    monkeypatch.undo()
    result = collector.collect()

    assert manifest.exists()
    assert result is not None
    assert _blobs(storage) == published
    assert result.blobs_removed == len(retired - published)


@pytest.mark.parametrize("how", ["truncated", "garbage", "unknown-schema"])
def test_a_damaged_receipted_manifest_is_evicted_and_cleanup_resumes(
    system, monkeypatch, how: str
) -> None:
    # Damaged content is a verdict: the image cannot be served, so its receipt
    # (derived metadata) must not hold the whole store's cleanup back forever.
    # The image is stored again when a request next needs it.
    _sessions, storage, collector = system
    _image(storage, "a" * 64)
    receipt = storage.root / f"{'a' * 64}.receipt.json"
    receipt.write_text("{}")
    _image(storage, "b" * 64)
    _damage_manifest(storage, "a" * 64, how, monkeypatch)
    _age(*_blobs(storage))

    result = collector.collect()

    assert result is not None
    assert not receipt.exists()
    assert _blobs(storage) == set()


def test_a_damaged_manifest_an_active_operation_names_is_not_evicted(system) -> None:
    sessions, storage, collector = system
    _image(storage, "a" * 64)
    receipt = storage.root / f"{'a' * 64}.receipt.json"
    receipt.write_text("{}")
    retired = _image(storage, "b" * 64)
    _age(*_blobs(storage))
    storage.layout.blob_path(f"sha256:{'a' * 64}").write_bytes(b"\xff not json")
    with sessions.begin() as session:
        session.add(
            ArtifactDistributionAssignment(
                plan_digest="f" * 64,
                node_id=NODE,
                generation=1,
                expires_at=NOW + timedelta(hours=1),
                model_artifact_set_sha256="d" * 64,
                objects=[],
                oci_image_digest="sha256:" + "a" * 64,
                oci_image_config_digest="sha256:" + "9" * 64,
                oci_archive_sha256="a" * 64,
                state="active",
                created_at=NOW,
                updated_at=NOW,
            )
        )

    assert collector.collect() is None

    assert receipt.exists()
    assert retired <= _blobs(storage)


def test_a_damaged_manifest_reads_as_cache_loss_so_the_next_request_prepares_it(
    system,
) -> None:
    # Catches a damaged manifest surfacing as a retryable "unavailable" error
    # that no preparation ever repairs: it must take the cache-miss path.
    _sessions, storage, _collector = system
    _image(storage, "a" * 64)
    storage.layout.blob_path(f"sha256:{'a' * 64}").write_bytes(b'{"mediaType": "tr')

    assert storage.build_archive_available("a" * 64, 1024) is False
    with pytest.raises(Exception):  # noqa: B017 -- damaged bytes never returned; same-content preparation follows
        storage.existing_archive("a" * 64, 1024)
    place_test_image(storage, "a" * 64, 1024)
    assert storage.build_archive_available("a" * 64, 1024)
    assert storage.existing_archive("a" * 64, 1024) is not None
    place_test_image(storage, "b" * 64, 1024)
    assert storage.build_archive_available("b" * 64, 1024)


def test_unlistable_receipts_delete_nothing(system) -> None:
    # A directory that cannot be listed must not read as "nothing is published".
    _sessions, storage, collector = system
    published = _image(storage, "a" * 64)
    receipts = storage.root
    (receipts / f"{'a' * 64}.receipt.json").write_text("{}")
    _age(*_blobs(storage))
    receipts.chmod(0o311)  # searchable, so the layout is reachable, but not listable
    try:
        if os.access(receipts, os.R_OK):
            pytest.skip("permissions are not enforced for this user")
        assert collector.collect() is None
    finally:
        receipts.chmod(0o755)

    assert published <= _blobs(storage)
    assert collector.collect() is not None
    assert published <= _blobs(storage)


def test_collection_runs_once_per_interval(system) -> None:
    _sessions, storage, collector = system
    _age(*_image(storage, "b" * 64))
    assert collector.tick() is True
    _age(*_image(storage, "c" * 64))
    assert collector.tick() is False
    assert len(_blobs(storage)) > 0


def test_after_the_upload_expires_a_fresh_request_rebuilds_it(tmp_path: Path) -> None:
    """An archive that never converted is dropped at 24 h, then built again."""

    sessions, bundles, now, node_id, revision = recipe_build_setup(tmp_path)
    storage = FilesystemRuntimeImageStorage(tmp_path / "images")
    builds = RecipeBuildService(
        sessions,
        bundles=bundles,
        build_archive_available=storage.build_archive_available,
        prepared_builds=storage.find_build,
    )
    plan = builds.plan(revision.id, node_id, now=now)
    upload = storage.root / ("8" * 64)
    storage.root.mkdir(parents=True, exist_ok=True)
    upload.write_bytes(b"docker archive")
    _age(upload)
    with sessions.begin() as session:
        build = session.get(RecipeBuild, plan.build_id)
        assert build is not None
        build.state = "succeeded"
        build.image_digest = "sha256:" + "d" * 64
        build.oci_layout_sha256 = "8" * 64
        build.image_bytes = 14
        build.updated_at = now - timedelta(days=3)

    ImageStoreCollector(
        sessions, tmp_path / "images", clock=lambda: now, store=storage.layout
    ).collect()
    assert not upload.exists()

    builds.plan(revision.id, node_id, now=now)  # the fresh run request
    with sessions() as session:
        build = session.get(RecipeBuild, plan.build_id)
        assert build is not None
        assert (build.state, build.oci_layout_sha256) == ("planned", None)

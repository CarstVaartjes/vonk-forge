"""Deferred storage removals retry on their wait cadence, not every pass."""

from __future__ import annotations

from datetime import timedelta

import pytest

from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_control.models.cache import ArtifactLifecycleGate
from vonk_control.models.execution import RecipeInstallation
from vonk_control.settings import STORAGE_SCAN_INTERVAL_SECONDS
from vonk_control.unused_storage_collection.common import _Kept
from vonk_control.waits.persisted import read_wait, schedule_wait

from .test_catalog_revision_collection import NOW, Catalog
from .unused_storage_collection_support import AN_IMAGE, FakeLifecycle, _collector


def test_a_deferred_installation_waits_a_scan_before_retrying(
    world: Catalog,
) -> None:
    """Catches the due-wait backstop calling uninstall on every worker pass."""

    old = world.revision("glm", 1)
    world.revision("glm", 2, head="active")
    installation, _ = world.workload(old, run="stopped")
    lifecycle = FakeLifecycle(world.sessions)
    collector = _collector(world, lifecycle)
    with world.sessions.begin() as session:
        row = session.get(RecipeInstallation, installation)
        assert row is not None
        schedule_wait(row, NOW, now=NOW, reason=WaitReason.CLEANUP_UNCONFIRMED)

    collector.redrive_installation(installation)
    assert lifecycle.removed == [installation]
    # The next due-wait pass arrives immediately: the wait must have moved.
    collector.redrive_installation(installation)
    assert lifecycle.removed == [installation]
    with world.sessions() as session:
        row = session.get(RecipeInstallation, installation)
        assert row is not None
        wait = read_wait(row)
        assert wait is not None
        assert wait.next_check == NOW + timedelta(seconds=STORAGE_SCAN_INTERVAL_SECONDS)

    world.now += timedelta(seconds=STORAGE_SCAN_INTERVAL_SECONDS)
    collector.redrive_installation(installation)
    assert lifecycle.removed == [installation, installation]


def test_a_deferred_artifact_waits_a_scan_before_retrying(
    world: Catalog, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches the due-wait backstop re-running a kept removal every pass."""

    collector = _collector(world, image_cache_root=tmp_path)
    with world.sessions.begin() as session:
        gate = ArtifactLifecycleGate(
            artifact_kind="runtime-image",
            artifact_sha256=AN_IMAGE,
            updated_at=NOW,
        )
        session.add(gate)
        schedule_wait(gate, NOW, now=NOW, reason=WaitReason.CLEANUP_UNCONFIRMED)
    attempts: list[str] = []

    def still_used(*_args: object) -> None:
        attempts.append(AN_IMAGE)
        raise _Kept("still referenced")

    monkeypatch.setattr(collector, "_remove_receipt", still_used)

    collector.redrive_artifact("runtime-image", AN_IMAGE)
    assert attempts == [AN_IMAGE]
    collector.redrive_artifact("runtime-image", AN_IMAGE)
    assert attempts == [AN_IMAGE]
    with world.sessions() as session:
        gate = session.get(ArtifactLifecycleGate, ("runtime-image", AN_IMAGE))
        assert gate is not None
        wait = read_wait(gate)
        assert wait is not None
        assert wait.next_check == NOW + timedelta(seconds=STORAGE_SCAN_INTERVAL_SECONDS)

    world.now += timedelta(seconds=STORAGE_SCAN_INTERVAL_SECONDS)
    collector.redrive_artifact("runtime-image", AN_IMAGE)
    assert attempts == [AN_IMAGE, AN_IMAGE]

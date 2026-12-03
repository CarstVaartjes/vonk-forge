from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.capability_reply import (
    CapabilityReason,
    ControllerCapability,
)
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.artifact_jobs.maintenance import ArtifactMaintenanceCadence
from vonk_control.capabilities import CapabilityRegistry
from vonk_control.capability_contract import CapabilityAvailability
from vonk_control.fleet_profiles.run_switch_adapter import RunSwitchFleetProfileAdapter
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.gateway.route_runtime import AtomicRouteBundlePublisher
from vonk_control.jobs.queue import JobService
from vonk_control.model_cache.service import FleetUninstaller, ModelCacheService
from vonk_control.model_primitives import Base
from vonk_control.presence import ManagementAddressPolicy
from vonk_control.recipe_operations.operation_worker import RecipeOperationWorker
from vonk_control.recipe_routes.publisher import AtomicRecipeRoutePublisher
from vonk_control.recipe_routes.service import RecipeRouteService
from vonk_control.run_switch_operations.service import RunSwitchOperationService
from vonk_control.runtime_image_preparation.storage import (
    FilesystemRuntimeImageStorage,
)
from vonk_control.telemetry import maintenance as telemetry_maintenance
from vonk_control.worker.assembly import assemble_production_worker
from vonk_control.worker.loop import Worker

from .test_worker import _failures


def _jobs(tmp_path) -> JobService:
    engine = create_engine(f"sqlite:///{tmp_path / 'production-worker.sqlite'}")
    Base.metadata.create_all(engine)
    return JobService(
        sessionmaker(engine, expire_on_commit=False),
        clock=lambda: datetime(2026, 8, 5, tzinfo=UTC),
    )


def test_production_worker_leaves_unregistered_work_queued(
    tmp_path,
) -> None:
    jobs = _jobs(tmp_path)
    job = jobs.enqueue("probe", "operator", "a" * 40, [], {})

    assert (
        Worker(jobs, "worker", {}, coordinator_failures=_failures(tmp_path)).run_once()
        is False
    )
    persisted = jobs.get(job.id)
    assert persisted.state == "queued"
    assert persisted.status_reason is None
    assert persisted.current_attempt == 0


def test_production_worker_does_not_claim_agent_owned_upgrade_parent(
    tmp_path,
) -> None:
    jobs = _jobs(tmp_path)
    job = jobs.enqueue("agent-upgrade", "operator", "a" * 40, [], {})

    assert (
        Worker(jobs, "worker", {}, coordinator_failures=_failures(tmp_path)).run_once()
        is False
    )
    persisted = jobs.get(job.id)
    assert persisted.state == "queued"
    assert persisted.status_reason is None
    assert persisted.current_attempt == 0


@pytest.mark.parametrize(
    "coordinator", ["fleet_profiles", "run_switches", "recoveries", "build_cleanup"]
)
def test_recipe_worker_services_routes_while_coordinators_are_active(
    tmp_path, coordinator
) -> None:
    calls: list[str] = []
    engine = create_engine(f"sqlite:///{tmp_path / 'fair-worker.sqlite'}")
    Base.metadata.create_all(engine)

    class Coordinator:
        def tick(self, run_id: str | None = None) -> bool:
            calls.append(coordinator)
            return True

    class Routes(RecipeRouteService):
        def __init__(self) -> None:
            pass

        def maintain(self) -> bool:
            calls.append("routes")
            return False

    active = Coordinator()
    worker = RecipeOperationWorker(
        sessionmaker(engine, expire_on_commit=False),
        Routes(),
        clock=lambda: datetime(2026, 8, 6, tzinfo=UTC),
        fleet_profiles=active if coordinator == "fleet_profiles" else None,
        run_switches=active if coordinator == "run_switches" else None,
        recoveries=active if coordinator == "recoveries" else None,
        build_cleanup=active.tick if coordinator == "build_cleanup" else None,
    )

    assert worker.tick() is True
    assert calls == [coordinator, "routes"]


def test_production_builder_wires_recipe_operations_and_housekeeping(
    tmp_path,
    request,
    monkeypatch,
) -> None:

    registry = CapabilityRegistry()
    guard = registry.guard

    def forbid_gateway(capability, *args, **kwargs):
        assert capability != ControllerCapability.GATEWAY_KEYS
        return guard(capability, *args, **kwargs)

    monkeypatch.setattr(registry, "guard", forbid_gateway)
    engine = create_engine(f"sqlite:///{tmp_path / 'builder.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    current = datetime(2026, 8, 6, tzinfo=UTC)

    def clock():
        return current

    jobs = JobService(sessions, clock=clock)
    route_root = tmp_path / "routes"
    publisher = AtomicRouteBundlePublisher(
        route_root,
    )

    agent_jobs = AgentJobService(sessions, clock=clock)
    uninstaller = FleetUninstaller()
    model_cache = ModelCacheService(
        sessions, tmp_path / "models", clock=clock, fleet_uninstaller=uninstaller
    )
    request.addfinalizer(model_cache.close)

    worker = assemble_production_worker(
        jobs=jobs,
        sessions=sessions,
        agent_jobs=agent_jobs,
        publisher=publisher,
        management_policy=ManagementAddressPolicy.parse("10.0.0.0/24"),
        clock=clock,
        worker_id="control-worker-test",
        capabilities=registry,
        distributed_start_timeout_seconds=1800,
        artifact_job_root=tmp_path / "artifact-jobs" / "blobs",
        artifact_job_storage_max_bytes=16 * 1024**3,
        artifact_job_retention_seconds=7 * 24 * 60 * 60,
        artifact_job_reconcile_interval_seconds=3600,
        artifact_job_reconcile_batch_limit=1000,
        model_cache=model_cache,
        fleet_uninstaller=uninstaller,
        agent_artifact_root=tmp_path / "agent-artifacts",
        recipe_image_artifact_root=tmp_path / "agent-artifacts",
    )

    assert isinstance(worker._recipes, RecipeOperationWorker)
    assert isinstance(worker._recipes._routes, RecipeRouteService)
    run_switches = worker._recipes._run_switches
    assert isinstance(run_switches, RunSwitchOperationService)
    assert run_switches._lifecycle is not None
    assert run_switches._lifecycle._distributed_start_timeout_seconds == 1800
    # The cache's own binding, not the capability proxy: fleet removal uninstalls.
    assert uninstaller.lifecycle is run_switches._lifecycle
    assert not hasattr(worker, "_updates")
    assert not hasattr(worker, "_packages")
    assert not hasattr(worker, "_validation")
    assert not hasattr(worker, "_reconciliations")
    route_publisher = worker._recipes._routes._publisher
    assert isinstance(route_publisher, AtomicRecipeRoutePublisher)
    assert route_publisher._publisher is publisher
    assert isinstance(
        worker._housekeeping,
        telemetry_maintenance.TelemetryMaintenanceCadence,
    )
    assert isinstance(
        worker._housekeeping._maintenance,
        telemetry_maintenance.TelemetryMaintenance,
    )
    assert isinstance(worker._artifact_housekeeping, ArtifactMaintenanceCadence)
    assert worker._artifact_housekeeping._batch_limit == 1000
    worker._artifact_housekeeping()
    current += timedelta(seconds=3600)
    worker._artifact_housekeeping()
    maintenance_state = json.loads(
        (tmp_path / "artifact-jobs" / "blobs" / ".maintenance.json").read_text()
    )
    assert maintenance_state["last_success_at"] == current.isoformat()
    fleet_profiles = worker._recipes._fleet_profiles
    assert isinstance(fleet_profiles, FleetProfileService)
    assert isinstance(fleet_profiles._switch_adapter, RunSwitchFleetProfileAdapter)
    assert fleet_profiles._switch_adapter._run_switch is run_switches
    assert run_switches._artifact_phase_executor is not None
    image_production = next(
        owner
        for owner in (
            getattr(closer, "__self__", None) for closer in worker._background_closers
        )
        if owner is not None and hasattr(owner, "scheduler")
    )
    assert image_production.scheduler is not None
    scheduler = image_production.scheduler
    assert scheduler.tick in worker._background_services
    builds = run_switches._lifecycle._builds
    assert builds is not None
    prepared_builds = builds._prepared_builds
    archive_available = builds._build_archive_available
    assert prepared_builds is not None
    assert archive_available is not None
    assert cast(Any, prepared_builds).__self__.root == (
        tmp_path / "agent-artifacts" / "image-cache"
    )
    assert cast(Any, archive_available).__self__.root == (
        tmp_path / "agent-artifacts" / "image-cache"
    )
    worker.close()
    assert scheduler.executor._shutdown is True


def test_production_worker_binds_build_reuse_to_the_image_cache_root(tmp_path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'reuse-root.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    current = datetime(2026, 8, 6, tzinfo=UTC)

    def clock():
        return current

    jobs = JobService(sessions, clock=clock)
    publisher = AtomicRouteBundlePublisher(tmp_path / "routes")

    model_cache = ModelCacheService(sessions, tmp_path / "models", clock=clock)
    agent_root = tmp_path / "agent-artifacts"
    image_root = tmp_path / "recipe-image-artifacts"
    worker = assemble_production_worker(
        jobs=jobs,
        sessions=sessions,
        agent_jobs=AgentJobService(sessions, clock=clock),
        publisher=publisher,
        management_policy=ManagementAddressPolicy.parse("10.0.0.0/24"),
        clock=clock,
        worker_id="control-worker-reuse-root",
        distributed_start_timeout_seconds=1800,
        artifact_job_root=tmp_path / "artifact-jobs" / "blobs",
        artifact_job_storage_max_bytes=16 * 1024**3,
        artifact_job_retention_seconds=7 * 24 * 60 * 60,
        artifact_job_reconcile_interval_seconds=3600,
        artifact_job_reconcile_batch_limit=1000,
        model_cache=model_cache,
        fleet_uninstaller=FleetUninstaller(),
        agent_artifact_root=agent_root,
        recipe_image_artifact_root=image_root,
    )
    try:
        assert isinstance(worker._recipes, RecipeOperationWorker)
        run_switches = worker._recipes._run_switches
        assert isinstance(run_switches, RunSwitchOperationService)
        assert run_switches._lifecycle is not None
        builds = run_switches._lifecycle._builds
        assert builds is not None
        # Build reuse must read the same image cache the availability service
        # writes, not merely whatever the agent artifact root happens to be.
        prepared_builds = builds._prepared_builds
        archive_available = builds._build_archive_available
        assert prepared_builds is not None
        assert archive_available is not None
        assert cast(Any, prepared_builds).__self__.root == image_root / "image-cache"
        assert cast(Any, archive_available).__self__.root == image_root / "image-cache"
        assert cast(Any, prepared_builds).__self__.root != agent_root / "image-cache"
    finally:
        worker.close()
        model_cache.close()


@pytest.mark.parametrize(
    "owner",
    [
        "order_reconcile",
        "stop_admission_cleanup",
        "build_cleanup",
        "retirement_cleanup",
        "residue_cleanup",
        "fleet_profiles",
        "run_switches",
        "recoveries",
    ],
)
def test_recipe_coordinator_fault_is_local_rate_limited_and_recovers(tmp_path, owner):
    """Catches an early cleanup fault suppressing later profile and route owners."""
    jobs = _jobs(tmp_path)
    calls = []
    now = datetime(2026, 8, 6, tzinfo=UTC)
    broken = True

    def faulty(run_id: str | None = None):
        calls.append(owner)
        if broken:
            raise AssertionError("isolated fault")
        return True

    class Coordinator:
        tick = staticmethod(faulty)

    class Routes:
        def publish_run(self, run_id):
            raise AssertionError(run_id)

        def maintain(self):
            calls.append("routes")
            return True

    worker = RecipeOperationWorker(
        jobs._sessions,
        Routes(),
        clock=lambda: now,
        recoveries=Coordinator() if owner == "recoveries" else None,
        fleet_profiles=Coordinator() if owner == "fleet_profiles" else None,
        run_switches=Coordinator() if owner == "run_switches" else None,
        order_reconcile=faulty if owner == "order_reconcile" else None,
        stop_admission_cleanup=faulty if owner == "stop_admission_cleanup" else None,
        build_cleanup=faulty if owner == "build_cleanup" else None,
        retirement_cleanup=faulty if owner == "retirement_cleanup" else None,
        residue_cleanup=faulty if owner == "residue_cleanup" else None,
    )
    assert worker.tick()
    assert calls == [owner, "routes"]
    assert worker.tick()
    assert calls == [owner, "routes", "routes"]
    broken = False
    now += timedelta(seconds=5)
    assert worker.tick()
    assert calls == [owner, "routes", "routes", owner, "routes"]
    fresh = jobs.enqueue("probe", "admin", "abc", [], {})
    # Fair scheduling gives an active recipe source its own first turn.
    generic_worker = Worker(
        jobs,
        "fresh",
        {"probe": lambda _: {"done": True}},
        recipes=worker,
        coordinator_failures=_failures(tmp_path),
    )
    assert generic_worker.run_once()
    assert generic_worker.run_once()
    assert jobs.get(fresh.id).result == {"done": True}


def test_unusable_image_cache_root_leaves_the_other_lanes_running_and_heals(
    tmp_path, monkeypatch
) -> None:
    """Catches an optional image store, built eagerly at assembly, ending the process."""

    now = [datetime(2026, 8, 6, tzinfo=UTC)]

    def clock():
        return now[0]

    registry = CapabilityRegistry(clock=clock)
    engine = create_engine(f"sqlite:///{tmp_path / 'optional-image-cache.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    jobs = JobService(sessions, clock=clock)
    initialize = FilesystemRuntimeImageStorage.__init__
    faulty = True

    def unusable(self, *args, **kwargs):
        if faulty:
            raise OSError("image cache mount is stale")
        initialize(self, *args, **kwargs)

    monkeypatch.setattr(FilesystemRuntimeImageStorage, "__init__", unusable)
    worker = assemble_production_worker(
        jobs=jobs,
        sessions=sessions,
        agent_jobs=AgentJobService(sessions, clock=clock),
        publisher=AtomicRouteBundlePublisher(tmp_path / "routes"),
        management_policy=ManagementAddressPolicy.parse("10.0.0.0/24"),
        clock=clock,
        worker_id="control-worker-optional-image-cache",
        capabilities=registry,
        artifact_job_root=tmp_path / "artifact-jobs" / "blobs",
        artifact_job_storage_max_bytes=16 * 1024**3,
        artifact_job_retention_seconds=7 * 24 * 60 * 60,
        artifact_job_reconcile_interval_seconds=3600,
        artifact_job_reconcile_batch_limit=1000,
        agent_artifact_root=tmp_path / "agent-artifacts",
    )
    worker._handlers["healthy"] = lambda _request: {"done": True}

    receipt = tmp_path / "agent-artifacts" / "image-cache" / f"{'a' * 64}.receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text("{}")
    stamp = (now[0] - timedelta(days=3)).timestamp()
    os.utime(receipt, (stamp, stamp))

    def statuses():
        # Observation only: the worker's own ticks drive recovery.
        worker.run_once()
        return {
            status.capability: status
            for status in registry.statuses()
            if status.capability
            in {
                ControllerCapability.RUNTIME_IMAGE_STORAGE,
                ControllerCapability.IMAGE_COLLECTION,
            }
        }

    first = jobs.enqueue("healthy", "admin", "abc", [], {})
    worker.run_once()
    assert jobs.get(first.id).result == {"done": True}
    unavailable = statuses()
    assert set(unavailable) == {
        ControllerCapability.RUNTIME_IMAGE_STORAGE,
        ControllerCapability.IMAGE_COLLECTION,
    }
    for status in unavailable.values():
        assert status.availability == CapabilityAvailability.UNAVAILABLE
        assert status.reason == CapabilityReason.STORAGE_UNAVAILABLE

    faulty = False
    now[0] += timedelta(seconds=120)
    assert {status.availability for status in statuses().values()} == {
        CapabilityAvailability.AVAILABLE
    }
    fresh = jobs.enqueue("healthy", "admin", "abc", [], {})
    worker.run_once()
    assert jobs.get(fresh.id).result == {"done": True}
    worker.close()


def test_the_production_worker_runs_the_first_catalog_sync(tmp_path) -> None:
    """Catches the automatic catalog sync wired to no process at all."""

    started = threading.Event()

    class Catalog:
        def automatic_wait_delay(self) -> float:
            return 0.0  # a fresh install: no sync has recorded a wait

        def held_elsewhere(self) -> bool:
            return False

        def advance_automatic(self, interval_seconds, failures):
            started.set()
            return SimpleNamespace(failures=0, delay_seconds=interval_seconds)

    engine = create_engine(f"sqlite:///{tmp_path / 'worker.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)

    def clock():
        return datetime(2026, 11, 20, tzinfo=UTC)

    worker = assemble_production_worker(
        jobs=JobService(sessions, clock=clock),
        sessions=sessions,
        agent_jobs=AgentJobService(sessions, clock=clock),
        publisher=AtomicRouteBundlePublisher(tmp_path / "routes"),
        management_policy=ManagementAddressPolicy.parse("10.0.0.0/24"),
        clock=clock,
        worker_id="control-worker-test",
        artifact_job_root=tmp_path / "artifact-jobs" / "blobs",
        artifact_job_storage_max_bytes=16 * 1024**3,
        artifact_job_retention_seconds=7 * 24 * 60 * 60,
        artifact_job_reconcile_interval_seconds=3600,
        artifact_job_reconcile_batch_limit=1000,
        catalog_sync=cast(Any, Catalog()),
    )
    try:
        for _ in range(5):
            worker.run_once()
            if started.is_set():
                break
        assert started.wait(timeout=10)
    finally:
        worker.close()

"""Fleet removal reuses its owners and proves exact effects after restart."""

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from vonk_forge_contracts import ModelDefinition, document_sha256

from vonk_agent_protocol.agent_operations import AgentOperation
from vonk_agent_protocol.capability_reply import ControllerCapability
from vonk_agent_protocol.inventory import ModelStoreObject
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheCode
from vonk_agent_protocol.state_machines import (
    InstallationState,
    NodeIdentityState,
    RunState,
)
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.artifact_jobs.lifecycle import (
    ArtifactIdentity,
    require_reference_open,
)
from vonk_control.cache_removal_review import CacheAssetDisposition
from vonk_control.capabilities import CapabilityRegistry
from vonk_control.catalog.entities import CatalogEntityService
from vonk_control.cluster_mappings import ClusterMappingService
from vonk_control.distributed_recovery.common import (
    _settle_unrecoverable,
    release_inactive_run_claims_in_session,
)
from vonk_control.fleet_profile_contract.definitions import (
    FleetProfileAssignmentInput,
    FleetProfileInput,
)
from vonk_control.fleet_profiles.contracts import FleetProfileAdmissionEffectBusy
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.inventory.repository import (
    InventoryRepository,
    NodeInventoryReport,
)
from vonk_control.machine_states import ENDED_UNPROVEN
from vonk_control.model_cache import states as model_cache_states
from vonk_control.model_cache.contract import ModelCacheRemovalPayload
from vonk_control.model_cache.errors import ModelCacheConflictInvalid
from vonk_control.model_cache.fleet_removal_contract import (
    STORE_RETENTION_MAX_AGE,
    FleetRemovalDisposition,
)
from vonk_control.model_cache.persistence import _store_operation_payload
from vonk_control.model_cache.service import FleetUninstaller, ModelCacheService
from vonk_control.model_primitives import Base
from vonk_control.models.cache import (
    ArtifactLifecycleGate,
    ModelCacheOperation,
    ModelCacheSet,
)
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.operations.contract import AvailabilityOperationFailure
from vonk_control.spark_store_retention import store_retention_request
from vonk_control.strict_json import read_stored_model

from .display_fixtures import reworded
from .lifecycle_simulation.reach_world import (
    MODEL_SELECTOR,
    WEIGHTS,
    build_reach_world,
)
from .lifecycle_simulation.world import SOLO
from .model_cache_support import _artifact, _download
from .recipe_operations_support import (
    NOW,
    installed_recipe,
    setup_services,
    started_recipe,
)
from .test_catalog_revision_collection import NODE, Catalog
from .test_model_removal_reference_lifecycle import (
    _one_model,
    _register_model,
    _removal_service,
)
from .test_model_removal_worker_postgres import _prepare_removal_target
from .unused_storage_collection_support import _agents_succeed, _profile


def submit_model_download(cache: ModelCacheService, tmp_path: Path) -> None:
    downloaded = _download(
        cache,
        [_artifact(tmp_path, b"fresh request")],
        model_content_sha256="a" * 64,
        request_key=str(uuid4()),
    )
    assert downloaded.state == LifecycleState.SUCCEEDED, downloaded.last_error


def inventory(
    sessions,
    node_id: str,
    now: datetime,
    objects: list[ModelStoreObject] | None,
    *,
    collected_before: timedelta = timedelta(0),
    capabilities: tuple[str, ...] = (),
) -> None:
    InventoryRepository(sessions, clock=lambda: now).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": node_id,
                    "observed_at": now - collected_before,
                    "disk_total_bytes": 1000,
                    "disk_free_bytes": 900,
                    "host_memory_total_bytes": 1000,
                    "host_memory_free_bytes": 900,
                    "gpu_memory_total_bytes": 1000,
                    "gpu_memory_free_bytes": 900,
                    "gpu_count": 1,
                    "memory_pool": "shared",
                    "artifact_store_read_only": False,
                    "capabilities": capabilities,
                    "model_objects": objects,
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                }
            )
        )
    )


def test_finished_recipe_model_eviction_is_exact_durable_and_waits_for_evidence(
    postgres_engine, tmp_path: Path
) -> None:
    """Catches NAS-only removal and success inferred from an eviction request.

    The managed NAS store is real; the Spark verdict is the production wire
    contract, returned through the real PostgreSQL inventory repository.
    """
    Base.metadata.create_all(postgres_engine)
    world = Catalog(postgres_engine)
    second = "spk_" + "2" * 32
    with world.sessions.begin() as session:
        session.add(AgentNode(node_id=second, state=NodeIdentityState.ACTIVE))
    now = [datetime.now(UTC)]
    cache = ModelCacheService(
        world.sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now[0],
    )
    try:
        selector, _model_digest, path = _prepare_removal_target(
            cache,
            world.sessions,
            tmp_path,
            slug="finished-model",
            data=b"finished weights",
        )
        obj = ModelStoreObject(sha256=path.name, bytes=path.stat().st_size)
        inventory(world.sessions, NODE, now[0], [obj])
        inventory(world.sessions, second, now[0], [obj])
        review = cache.review_fleet_model_removal(selector)
        assert review.fleet is not None
        assert review.fleet.nas_remove
        assert review.fleet.targets[0].reclaimable_bytes == len(b"finished weights")
        key = str(uuid4())
        accepted = cache.remove_fleet_model_selector(
            selector,
            actor="operator",
            request_key=key,
            review_digest=review.review_digest,
        )
        assert accepted.state == LifecycleState.QUEUED
        with world.sessions() as session:
            request = store_retention_request(session, NODE, now[0])
        assert request is not None
        assert request.remove_model_objects == [obj.sha256]
        cache.advance_removals()
        assert cache.get_operation(accepted.id).state != LifecycleState.SUCCEEDED
        assert path.exists()
        cache.close()
        cache = ModelCacheService(
            world.sessions,
            tmp_path / "nas",
            free_fraction=0,
            fixture_sources=True,
            clock=lambda: now[0],
        )
        replay = cache.remove_fleet_model_selector(
            selector,
            actor="operator",
            request_key=key,
            review_digest=review.review_digest,
        )
        assert replay.id == accepted.id
        now[0] += timedelta(seconds=60)
        inventory(world.sessions, NODE, now[0], [])
        cache.advance_removals()
        assert cache.get_operation(accepted.id).state != LifecycleState.SUCCEEDED
        now[0] += timedelta(seconds=60)
        inventory(world.sessions, second, now[0], [])
        for _ in range(6):
            cache.advance_removals()
        result = cache.get_operation(accepted.id)
        assert result.state == LifecycleState.SUCCEEDED, result.last_error
        assert not path.exists()
        assert result.fleet is not None
        assert result.fleet.confirmed_nodes == [
            NODE,
            second,
        ]
        assert result.result is not None
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


def test_fleet_removal_confirms_from_a_report_a_slow_agent_clock_stamped_early(
    postgres_engine, tmp_path: Path
) -> None:
    """Catches judging store evidence by the agent stamp: a Spark whose clock is
    10 minutes slow (or whose report was collected that long before sending)
    never looked "collected after acceptance", so removal waited for fresh
    model-store evidence forever."""
    Base.metadata.create_all(postgres_engine)
    world = Catalog(postgres_engine)
    slow = timedelta(minutes=10)
    now = [datetime.now(UTC)]
    cache = ModelCacheService(
        world.sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now[0],
    )
    try:
        selector, _model_digest, path = _prepare_removal_target(
            cache, world.sessions, tmp_path, slug="slow-clock", data=b"slow weights"
        )
        obj = ModelStoreObject(sha256=path.name, bytes=path.stat().st_size)
        inventory(world.sessions, NODE, now[0], [obj], collected_before=slow)
        review = cache.review_fleet_model_removal(selector)
        assert review.fleet is not None
        assert review.fleet.nas_remove
        accepted = cache.remove_fleet_model_selector(
            selector,
            actor="operator",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        now[0] += timedelta(seconds=60)
        inventory(world.sessions, NODE, now[0], [], collected_before=slow)
        for _ in range(6):
            cache.advance_removals()
        result = cache.get_operation(accepted.id)
        assert result.state == LifecycleState.SUCCEEDED, result.last_error
        assert not path.exists()
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


@pytest.mark.parametrize("download_active", [False, True])
def test_shared_content_is_retained_on_nas_and_spark(
    postgres_engine, tmp_path: Path, download_active: bool
) -> None:
    """Retain bytes a kept set lists and another model's active download ownership.

    Sharing is set membership: the sibling is either cached (its set lists the
    object) or downloading (an in-progress operation names it).
    """
    Base.metadata.create_all(postgres_engine)
    world = Catalog(postgres_engine)
    now = datetime.now(UTC)
    cache = ModelCacheService(
        world.sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now,
    )
    try:
        selector, _, path = _prepare_removal_target(
            cache, world.sessions, tmp_path, slug="shared-model", data=b"abc"
        )
        if download_active:
            other_selector = _register_model(
                world.sessions, _one_model(tmp_path, "other-model", b"abc")
            )
            other_download = cache.download_model_selector(
                other_selector, actor="operator", request_key=str(uuid4())
            )
        else:
            _prepare_removal_target(
                cache, world.sessions, tmp_path, slug="other-model", data=b"abc"
            )
            other_download = None
        if other_download is not None:
            assert other_download.state == LifecycleState.QUEUED
        inventory(
            world.sessions,
            NODE,
            now,
            [ModelStoreObject(sha256=path.name, bytes=path.stat().st_size)],
        )
        review = cache.review_fleet_model_removal(selector)
        assert review.fleet is not None
        assert (
            review.fleet.targets[0].objects[0].disposition
            == FleetRemovalDisposition.RETAIN
        )
        accepted = cache.remove_fleet_model_selector(
            selector,
            actor="operator",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        for _ in range(5):
            cache.advance_removals()
        assert cache.get_operation(accepted.id).state == LifecycleState.SUCCEEDED
        assert path.read_bytes() == b"abc"
        if other_download is not None:
            observed = cache.get_operation(other_download.id)
            assert observed.state == LifecycleState.QUEUED
            assert observed.cancellation is None
            assert observed.request_key == other_download.request_key
            # Reopening the service must see the same durable active owner;
            # shared files are retention evidence, never cancellation authority.
            cache.close()
            cache = ModelCacheService(
                world.sessions,
                tmp_path / "nas",
                free_fraction=0,
                fixture_sources=True,
                clock=lambda: now,
            )
            resumed = cache.get_operation(other_download.id)
            assert resumed.state == LifecycleState.QUEUED
            assert resumed.cancellation is None
        with world.sessions() as session:
            request = store_retention_request(session, NODE, now)
        assert request is not None
        assert not request.remove_model_objects
    finally:
        cache.close()


def _refreshed_model(sessions, document_id: str, stored: object, digest: str) -> str:
    """Publish a metadata-only revision of a model; returns the new head digest."""

    definition = ModelDefinition.model_validate(stored)
    document = reworded(definition, "refreshed").model_dump(mode="json")
    catalog = CatalogEntityService(sessions, clock=lambda: NOW)
    revised = catalog.revise(document_id, document, actor="admin")
    catalog.resolve(revised.id, actor="admin")
    head = document_sha256(document)
    assert head != digest
    return head


@pytest.mark.parametrize(
    ("installation_count", "refreshed"), [(1, False), (2, False), (1, True)]
)
def test_unused_installation_uninstalls_through_existing_job(
    postgres_engine, tmp_path: Path, installation_count: int, refreshed: bool
) -> None:
    """Catches a parallel deleter and siblings competing with their own parent
    for the same model. Every uninstall uses the real job and result path.

    ``refreshed`` removes the model by a newer catalog revision: an
    installation of the earlier revision holds the same lineage's files and is
    uninstalled too, so the removal ends instead of waiting out its deadline.
    """

    sessions, lifecycle, _, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine, nodes=installation_count, mapping_node_count=1
    )
    first = installed_recipe(
        lifecycle, mapping_id, build_id, nodes[:1], request_id=str(uuid4())
    )
    with sessions() as session:
        installation = session.get(RecipeInstallation, first.owner_id)
        assert installation is not None
        assert installation.model_content_sha256 is not None
        selector = installation.model_content_sha256
        revision_id = installation.recipe_revision_id
        model = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.content_digest == selector
            )
        )
        assert model is not None
        model_row = (model.document_id, model.document, model.content_digest)
    if refreshed:
        selector = _refreshed_model(sessions, *model_row)
    if installation_count == 2:
        mappings = ClusterMappingService(sessions)
        mapped = mappings.preview(revision_id, nodes[1:], {}, "admin")
        second_mapping = mappings.materialize(mapped, actor="admin", now=NOW)
        installed_recipe(
            lifecycle, second_mapping, build_id, nodes[1:], request_id=str(uuid4())
        )
    now = [NOW + timedelta(seconds=1)]
    cache = ModelCacheService(
        sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now[0],
    )
    cache._fleet_uninstaller.lifecycle = lifecycle
    try:
        for node in nodes:
            inventory(sessions, node, now[0], [])
        review = cache.review_fleet_model_removal(selector)
        assert review.fleet is not None
        assert all(
            effect.disposition == FleetRemovalDisposition.REMOVE
            for target in review.fleet.targets
            for effect in target.installations
        )
        accepted = cache.remove_fleet_model_selector(
            selector,
            actor="admin",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        cache.advance_removals()
        completed: set[str] = set()
        for _ in range(installation_count):
            with sessions() as session:
                child = session.scalar(
                    select(Job).where(
                        Job.kind == AgentOperation.RECIPE_UNINSTALL,
                        Job.id.not_in(completed),
                    )
                )
                assert child is not None, cache.get_operation(accepted.id).last_error
                child_id = child.id
            for node in lifecycle.get(child_id).nodes:
                lifecycle.record_node_result(
                    child_id, node, succeeded=True, evidence={}
                )
            completed.add(child_id)
            now[0] += timedelta(seconds=60)
            for node in nodes:
                inventory(sessions, node, now[0], [])
            for _ in range(4):
                cache.advance_removals()
        result = cache.get_operation(accepted.id)
        assert result.state == LifecycleState.SUCCEEDED, result.last_error
        with sessions() as session:
            assert all(
                row.state == InstallationState.UNINSTALLED
                for row in session.scalars(select(RecipeInstallation))
            )
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


def test_removal_waits_for_an_uninstall_that_waits_and_finishes_once_it_ends(
    postgres_engine, tmp_path: Path
) -> None:
    """An uninstall waiting on its worker has not ended: the removal waits for it.

    It was read as ended and the removal deferred as a failure, while every
    other reader counts that wait as live.
    """
    sessions, lifecycle, _, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine, nodes=1
    )
    first = installed_recipe(
        lifecycle, mapping_id, build_id, nodes, request_id=str(uuid4())
    )
    with sessions() as session:
        installation = session.get(RecipeInstallation, first.owner_id)
        assert installation is not None
        selector = installation.model_content_sha256
    assert selector is not None
    now = [NOW + timedelta(seconds=1)]
    cache = ModelCacheService(
        sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now[0],
    )
    cache._fleet_uninstaller.lifecycle = lifecycle
    try:
        inventory(sessions, nodes[0], now[0], [])
        review = cache.review_fleet_model_removal(selector)
        accepted = cache.remove_fleet_model_selector(
            selector,
            actor="admin",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        cache.advance_removals()
        with sessions.begin() as session:
            child = session.scalar(
                select(Job).where(Job.kind == AgentOperation.RECIPE_UNINSTALL)
            )
            assert child is not None, cache.get_operation(accepted.id).last_error
            child_id, child_state = child.id, child.state
            # Its order waits; the parent mirrors that wait.
            child.state = LifecycleState.NEEDS_OPERATOR.value
        for _ in range(2):
            cache.advance_removals()
        waiting = cache.get_operation(accepted.id)
        assert waiting.state not in {
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
        }, waiting.last_error
        assert "ended" not in (waiting.last_error or "")

        with sessions.begin() as session:
            healed = session.get(Job, child_id)
            assert healed is not None
            healed.state = child_state
        for node in lifecycle.get(child_id).nodes:
            lifecycle.record_node_result(child_id, node, succeeded=True, evidence={})
        now[0] += timedelta(seconds=60)
        inventory(sessions, nodes[0], now[0], [])
        for _ in range(4):
            cache.advance_removals()
        result = cache.get_operation(accepted.id)
        assert result.state == LifecycleState.SUCCEEDED, result.last_error
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


# What setup_services' Spark advertises, so a run can still start.
_RUNNABLE = ("runtime.vonk.v1", "recipe.image.pull.v1", "recipe.operations.v1")


@pytest.mark.parametrize(
    "case", ["idle", "failed-run", "unproven-stop", "profile-after-accept"]
)
def test_idle_installation_goes_with_its_cached_model(
    postgres_engine, tmp_path: Path, case: str
) -> None:
    """Catches ``model remove --unused`` keeping a cached model only because an
    idle installation (a finished sweep try) still records its NAS set.

    The cache is built behind its capability guard and bound as production
    assembly binds it (a binding written on the proxy left production without
    an uninstall owner). The review offers the removal and lists the uninstall;
    applying it uninstalls first, then removes the NAS set. A sweep try whose
    run ended failed is idle too: its exact Stop lands first, and a Stop that
    ended without proof is followed by a fresh one (a replayed request id kept
    the removal waiting for its deadline). A profile saved after acceptance
    ends the removal with its evidence; the set and installation stay.
    """
    sessions, lifecycle, _, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    installed = installed_recipe(
        lifecycle, mapping_id, build_id, nodes, request_id=str(uuid4())
    )
    now = [NOW + timedelta(seconds=1)]
    uninstaller = FleetUninstaller()
    cache = CapabilityRegistry(clock=lambda: now[0]).guard(
        ControllerCapability.MODEL_CACHE,
        ModelCacheService,
        lambda: ModelCacheService(
            sessions,
            tmp_path / "nas",
            free_fraction=0,
            fixture_sources=True,
            clock=lambda: now[0],
            fleet_uninstaller=uninstaller,
        ),
    )
    uninstaller.lifecycle = lifecycle
    try:
        with sessions() as session:
            installation = session.get(RecipeInstallation, installed.owner_id)
            assert installation is not None
            digest = installation.model_content_sha256
            assert digest is not None
        source = tmp_path / "source"
        source.mkdir()
        cached = _download(
            cache,
            [_artifact(source, b"swept weights", model_content_sha256=digest)],
            model_content_sha256=digest,
            request_key=str(uuid4()),
        )
        assert cached.state == LifecycleState.SUCCEEDED, cached.last_error
        with sessions.begin() as session:
            set_digest = session.scalar(
                select(ModelCacheSet.artifact_set_sha256).where(
                    ModelCacheSet.model_content_sha256 == digest
                )
            )
            assert set_digest is not None
            # The installation records the NAS set it was installed from.
            row = session.get(RecipeInstallation, installed.owner_id)
            assert row is not None
            row.model_artifact_set_sha256 = set_digest
        run_id: str | None = None
        if case in {"failed-run", "unproven-stop"}:
            run_id = started_recipe(
                sessions, lifecycle, installed.owner_id, nodes, request_id=str(uuid4())
            ).owner_id
            with sessions.begin() as session:
                run = session.get(RecipeRun, run_id)
                assert run is not None
                ranks = session.scalars(
                    select(RunNode).where(RunNode.run_id == run_id)
                ).all()
                for rank in ranks:
                    rank.state = RunState.FAILED
                _settle_unrecoverable(run, ranks, "fault: sweep try failed", now[0])
                release_inactive_run_claims_in_session(session, now[0])
        inventory(sessions, nodes[0], now[0], [], capabilities=_RUNNABLE)
        review = cache.review_fleet_model_removal(digest)
        assert review.fleet is not None
        effect = review.fleet.targets[0].installations[0]
        assert effect.installation_id == installed.owner_id
        assert effect.disposition == FleetRemovalDisposition.REMOVE, effect.detail
        assert review.fleet.nas_remove, review.fleet.nas_detail
        assert not review.blockers, review.blockers
        assert review.submittable
        accepted = cache.remove_fleet_model_selector(
            digest,
            actor="admin",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        if case == "profile-after-accept":
            with sessions() as session:
                row = session.get(RecipeInstallation, installed.owner_id)
                assert row is not None
                revision = session.get(CatalogDocumentRevision, row.recipe_revision_id)
                assert revision is not None
                recipe_selector = f"{revision.publisher}/{revision.slug}"
            FleetProfileService(sessions, clock=lambda: now[0]).create(
                FleetProfileInput(
                    name="Owner profile",
                    assignments=[
                        FleetProfileAssignmentInput(
                            recipe_selector=recipe_selector, spark_ids=list(nodes)
                        )
                    ],
                ),
                actor="admin",
            )
            for _ in range(2):
                cache.advance_removals()
            ended = cache.get_operation(accepted.id)
            # Newer intent wins: the removal has ended, with its evidence.
            assert ended.state not in model_cache_states.LIVE, ended.state
            assert ended.state != LifecycleState.SUCCEEDED
            assert ended.last_error
            with sessions() as session:
                assert session.get(ModelCacheSet, set_digest) is not None
                kept = session.get(RecipeInstallation, installed.owner_id)
                assert kept is not None
                assert kept.state == InstallationState.INSTALLED
            return
        if case in {"failed-run", "unproven-stop"}:
            cache.advance_removals()
            with sessions() as session:
                stop = session.scalar(
                    select(Job).where(Job.kind == AgentOperation.RECIPE_STOP)
                )
                assert stop is not None, cache.get_operation(accepted.id).last_error
                stop_id = stop.id
                assert (
                    session.scalar(
                        select(Job).where(Job.kind == AgentOperation.RECIPE_UNINSTALL)
                    )
                    is None
                )
            if case == "unproven-stop":
                # The Spark cannot prove the process gone: the run stays ended
                # but unproven, and the next pass sends a fresh Stop.
                for node in lifecycle.get(stop_id).nodes:
                    lifecycle.record_node_result(
                        stop_id, node, succeeded=False, evidence={}
                    )
                assert run_id is not None
                with sessions() as session:
                    unproven = session.get(RecipeRun, run_id)
                    assert unproven is not None
                    assert unproven.state in ENDED_UNPROVEN, unproven.state
                now[0] += timedelta(seconds=60)
                cache.advance_removals()
                with sessions() as session:
                    stop_id = session.scalar(
                        select(Job.id).where(
                            Job.kind == AgentOperation.RECIPE_STOP, Job.id != stop_id
                        )
                    )
                assert stop_id is not None, cache.get_operation(accepted.id).last_error
            _agents_succeed(sessions, lifecycle, stop_id)
            now[0] += timedelta(seconds=60)
        cache.advance_removals()
        with sessions() as session:
            # The NAS set waits for the uninstall it depends on.
            assert session.get(ModelCacheSet, set_digest) is not None
            child = session.scalar(
                select(Job).where(Job.kind == AgentOperation.RECIPE_UNINSTALL)
            )
            assert child is not None, cache.get_operation(accepted.id).last_error
            child_id = child.id
        for node in lifecycle.get(child_id).nodes:
            lifecycle.record_node_result(child_id, node, succeeded=True, evidence={})
        now[0] += timedelta(seconds=60)
        inventory(sessions, nodes[0], now[0], [], capabilities=_RUNNABLE)
        for _ in range(6):
            cache.advance_removals()
        result = cache.get_operation(accepted.id)
        assert result.state == LifecycleState.SUCCEEDED, result.last_error
        with sessions() as session:
            gone = session.get(RecipeInstallation, installed.owner_id)
            assert gone is not None
            assert gone.state == InstallationState.UNINSTALLED
            assert session.get(ModelCacheSet, set_digest) is None
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


@pytest.mark.parametrize("saved_profile", [True, False])
def test_profile_or_running_workload_retains_model_and_installation(
    postgres_engine, tmp_path: Path, saved_profile: bool
) -> None:
    """Catches request-led cleanup bypassing saved-profile or running owners."""
    sessions, lifecycle, _, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    installed_recipe(lifecycle, mapping_id, build_id, nodes, request_id=str(uuid4()))
    with sessions() as session:
        installation = session.scalar(select(RecipeInstallation))
        assert installation is not None
        assert installation.model_content_sha256 is not None
        installation_id, digest = installation.id, installation.model_content_sha256
        revision = session.get(CatalogDocumentRevision, installation.recipe_revision_id)
        assert revision is not None
        recipe_selector = f"{revision.publisher}/{revision.slug}"
    if saved_profile:
        world = object.__new__(Catalog)
        world.sessions = sessions
        _profile(world, recipe_selector, list(nodes))
    else:
        started_recipe(
            sessions, lifecycle, installation_id, nodes, request_id=str(uuid4())
        )
    now = NOW + timedelta(seconds=1)
    cache = ModelCacheService(
        sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now,
    )
    cache._fleet_uninstaller.lifecycle = lifecycle
    try:
        inventory(sessions, nodes[0], now, [])
        review = cache.review_fleet_model_removal(digest)
        assert review.fleet is not None
        assert not review.fleet.nas_remove
        assert (
            review.fleet.targets[0].installations[0].disposition
            == FleetRemovalDisposition.RETAIN
        )
        accepted = cache.remove_fleet_model_selector(
            digest,
            actor="admin",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        cache.advance_removals()
        assert cache.get_operation(accepted.id).state == LifecycleState.SUCCEEDED
        with sessions() as session:
            kept = session.get(RecipeInstallation, installation_id)
            assert kept is not None
            assert kept.state == InstallationState.INSTALLED
            assert (
                session.scalar(
                    select(Job).where(Job.kind == AgentOperation.RECIPE_UNINSTALL)
                )
                is None
            )
        # The plain review answers "referenced" by the same rule and names the
        # profile (#2354: "Saved references: none" for a model a profile assigns).
        details = [
            b.detail
            for b in cache.review_model_removal(digest).blockers
            if b.code == ModelCacheCode.REMOVAL_REFERENCED
        ]
        assert details
        if saved_profile:
            assert any("Coding" in detail for detail in details)
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


def test_a_file_shared_with_a_model_in_use_never_keeps_an_unused_model(
    postgres_engine, tmp_path: Path
) -> None:
    """Catches "referenced" decided by file digest (#2354): an unused model whose
    tokenizer a live operation of another model also names was kept on the NAS
    as referenced, while the plain review called it unused and removed it."""
    service, sessions = _removal_service(postgres_engine, tmp_path)
    try:
        model = _one_model(tmp_path, "unused", b"own weights")
        selector = _register_model(sessions, model)
        digest = document_sha256(model.model_dump(mode="json"))
        other = "b" * 64
        sources = {}
        for owner in (digest, other):
            sources[owner] = tmp_path / f"source-{owner[:8]}"
            sources[owner].mkdir()

        def files(owner: str, weights: bytes) -> list[dict[str, object]]:
            return [
                _artifact(sources[owner], weights, model_content_sha256=owner),
                _artifact(
                    sources[owner],
                    b"shared tokenizer",
                    artifact_id="tokenizer",
                    path="tokenizer.json",
                    model_content_sha256=owner,
                ),
            ]

        cached = _download(
            service,
            files(digest, b"own weights"),
            model_content_sha256=digest,
            request_key=str(uuid4()),
        )
        assert cached.state == LifecycleState.SUCCEEDED, cached.last_error
        # Another model's download is live and names the same tokenizer file.
        live = _download(
            service,
            files(other, b"other weights"),
            model_content_sha256=other,
            request_key=str(uuid4()),
            interrupt_after_bytes=1,
        )
        assert live.state not in {LifecycleState.SUCCEEDED, LifecycleState.FAILED}

        review = service.review_fleet_model_removal(selector)
        assert review.fleet is not None
        assert review.fleet.nas_remove, review.fleet.nas_detail
        assert not review.blockers
        assert not service.review_model_removal(selector).blockers
        # The shared file is kept per object, for the model that names it.
        shared = hashlib.sha256(b"shared tokenizer").hexdigest()
        kept = {a.sha256: a.disposition for a in review.assets}
        assert kept[shared] == CacheAssetDisposition.RETAIN_SHARED
    finally:
        service.close()


def test_profile_added_after_review_replans_without_fencing_or_deleting(
    postgres_engine, tmp_path: Path
) -> None:
    """Catches acceptance of an obsolete review after a profile acquires a pin."""

    sessions, lifecycle, _, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    installed_recipe(lifecycle, mapping_id, build_id, nodes, request_id=str(uuid4()))
    with sessions() as session:
        installation = session.scalar(select(RecipeInstallation))
        assert installation is not None
        assert installation.model_content_sha256 is not None
        revision = session.get(CatalogDocumentRevision, installation.recipe_revision_id)
        assert revision is not None
        digest, recipe = (
            installation.model_content_sha256,
            f"{revision.publisher}/{revision.slug}",
        )
    now = NOW + timedelta(seconds=1)
    cache = ModelCacheService(
        sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now,
    )
    cache._fleet_uninstaller.lifecycle = lifecycle
    try:
        inventory(sessions, nodes[0], now, [])
        old = cache.review_fleet_model_removal(digest)
        profiles = FleetProfileService(sessions, clock=lambda: now)
        profiles.create(
            FleetProfileInput(
                name="Owner profile",
                assignments=[
                    FleetProfileAssignmentInput(
                        recipe_selector=recipe, spark_ids=list(nodes)
                    )
                ],
            ),
            actor="admin",
        )
        with pytest.raises(ModelCacheConflictInvalid):
            cache.remove_fleet_model_selector(
                digest,
                actor="admin",
                request_key=str(uuid4()),
                review_digest=old.review_digest,
            )
        current = cache.review_fleet_model_removal(digest)
        assert current.fleet is not None
        assert not current.fleet.nas_remove
        receipt = cache.remove_fleet_model_selector(
            digest,
            actor="admin",
            request_key=str(uuid4()),
            review_digest=current.review_digest,
        )
        cache.advance_removals()
        assert cache.get_operation(receipt.id).state == LifecycleState.SUCCEEDED
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


@pytest.mark.usefixtures("damaged_json_rows")
@pytest.mark.parametrize("damage", ["deadline", "payload", "owner", "gate"])
def test_lost_owner_authority_expires_before_fresh_reference(
    postgres_engine, tmp_path: Path, damage: str
) -> None:
    """Catches an everlasting wait or releasing deletion gates while an agent
    still has a fresh eviction authority from the failed owner.
    """

    Base.metadata.create_all(postgres_engine)
    world = Catalog(postgres_engine)
    now = [datetime.now(UTC)]
    cache = ModelCacheService(
        world.sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now[0],
    )
    try:
        selector, _, path = _prepare_removal_target(
            cache,
            world.sessions,
            tmp_path,
            slug="bounded-wait",
            data=b"waiting weights",
        )
        inventory(
            world.sessions,
            NODE,
            now[0],
            [ModelStoreObject(sha256=path.name, bytes=path.stat().st_size)],
        )
        review = cache.review_fleet_model_removal(selector)
        receipt = cache.remove_fleet_model_selector(
            selector,
            actor="operator",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        assert receipt.fleet is not None
        with world.sessions() as session:
            grant = store_retention_request(session, NODE, now[0])
            assert grant is not None
            assert grant.remove_model_objects == [path.name]
        if damage == "deadline":
            now[0] = receipt.fleet.deadline_at + timedelta(seconds=1)
        else:
            with world.sessions.begin() as session:
                row = session.get(ModelCacheOperation, receipt.id)
                assert row is not None
                if damage == "payload":
                    row.payload = {}
                elif damage == "owner":
                    session.delete(row)
                else:
                    gate = session.get(
                        ArtifactLifecycleGate, ("model-object", path.name)
                    )
                    assert gate is not None
                    gate.removal_fence = str(uuid4())
        cache.advance_removals()
        if damage != "owner":
            ended = cache.get_operation(receipt.id)
            assert ended.state == LifecycleState.FAILED
            assert ended.failure is not None
            failure = read_stored_model(
                AvailabilityOperationFailure, ended.failure, from_json=True
            )
            assert failure.code == (
                ModelCacheCode.DOCUMENT_UNREADABLE
                if damage == "payload"
                else ModelCacheCode.REMOVAL_WAIT
            )
        assert path.exists()
        with world.sessions() as session:
            grant = store_retention_request(session, NODE, now[0])
            assert grant is not None
            assert grant.remove_model_objects == []
        cache.reconcile_removal_gates()
        with world.sessions() as session:
            gate = session.get(ArtifactLifecycleGate, ("model-object", path.name))
            # An open gate is deleted where it is released.
            assert (gate is None) == (damage == "deadline")
            assert gate is None or gate.removal_owner_id is not None
        # A lost owner retains its committed maximum authority bound. A
        # terminal owner can no longer renew a grant, so only its last TTL is
        # needed. Neither missing JSON nor a missing row becomes a forever wait.
        now[0] = (
            receipt.fleet.deadline_at + timedelta(seconds=1)
            if damage == "owner"
            else now[0] + STORE_RETENTION_MAX_AGE + timedelta(seconds=1)
        )
        # The bounded inventory cursor may be past this held gate. Let it wrap
        # through the normal next worker pass instead of targeting it manually.
        for _ in range(2):
            cache.reconcile_removal_gates()
        with world.sessions() as session:
            gate = session.get(ArtifactLifecycleGate, ("model-object", path.name))
            row = session.get(ModelCacheOperation, receipt.id)
            assert gate is None, (
                now[0],
                None if row is None else (row.state, row.updated_at, row.completed_at),
                gate.removal_authority_expires_at,
            )
        # Reacquire the exact content reference, rather than proving only that
        # unrelated work can proceed after the failed request.

        with world.sessions.begin() as session:
            require_reference_open(
                session, [ArtifactIdentity("model-object", path.name)], now=now[0]
            )
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


def test_changed_persisted_scope_never_authorizes_remote_eviction(
    postgres_engine, tmp_path: Path
) -> None:
    """Catches inventory trusting a structurally valid plan whose effects no
    longer match the operator's accepted digest.
    """

    Base.metadata.create_all(postgres_engine)
    world = Catalog(postgres_engine)
    now = datetime.now(UTC)
    cache = ModelCacheService(
        world.sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now,
    )
    try:
        selector, _, path = _prepare_removal_target(
            cache,
            world.sessions,
            tmp_path,
            slug="scope-integrity",
            data=b"accepted weights",
        )
        inventory(
            world.sessions,
            NODE,
            now,
            [ModelStoreObject(sha256=path.name, bytes=path.stat().st_size)],
        )
        review = cache.review_fleet_model_removal(selector)
        receipt = cache.remove_fleet_model_selector(
            selector,
            actor="operator",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        with world.sessions.begin() as session:
            row = session.get(ModelCacheOperation, receipt.id)
            assert row is not None

            plan = read_stored_model(
                ModelCacheRemovalPayload, row.payload, from_json=True
            )
            assert plan.fleet is not None
            plan.fleet.effects.targets[0].objects[0].object = ModelStoreObject(
                sha256="f" * 64, bytes=1
            )

            _store_operation_payload(row, "remove", plan)
        with world.sessions() as session:
            request = store_retention_request(session, NODE, now)
        assert request is not None
        assert request.remove_model_objects == []
        assert path.read_bytes() == b"accepted weights"
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


@pytest.mark.parametrize("spark_copy", [False, True])
def test_profile_draft_cannot_cross_accepted_fleet_object_fence(
    postgres_engine, tmp_path: Path, spark_copy: bool
) -> None:
    """Catches narrowing the draft guard to remote objects only: a fleet
    removal also owns NAS bytes before a Spark has copied them.
    """

    world = build_reach_world(tmp_path, postgres_engine)
    cache = world.reach.cache
    try:
        downloaded = cache.download_model_selector(
            MODEL_SELECTOR, actor="admin", request_key=str(uuid4())
        )
        cache.run_pending()
        assert cache.get_operation(downloaded.id).state == LifecycleState.SUCCEEDED
        now = cache._clock() + timedelta(seconds=1)
        for node in world.nodes:
            inventory(
                world.sessions,
                node,
                now,
                [
                    ModelStoreObject(
                        sha256=hashlib.sha256(WEIGHTS).hexdigest(), bytes=len(WEIGHTS)
                    )
                ]
                if spark_copy
                else [],
            )
        review = cache.review_fleet_model_removal(MODEL_SELECTOR)
        cache.remove_fleet_model_selector(
            MODEL_SELECTOR,
            actor="admin",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        with pytest.raises(FleetProfileAdmissionEffectBusy):
            world.controller.profiles.create(
                FleetProfileInput(
                    name="New owner profile",
                    assignments=[
                        FleetProfileAssignmentInput.model_validate(
                            world.assignment(SOLO, world.nodes[:1])
                        )
                    ],
                ),
                actor="admin",
            )
    finally:
        world.close()


def test_offline_spark_without_the_model_does_not_block_fleet_removal(
    postgres_engine, tmp_path: Path
) -> None:
    """Catches an enrolled Spark with no inventory refusing a model it never
    installed; the reporting Spark still gates its own objects."""
    Base.metadata.create_all(postgres_engine)
    world = Catalog(postgres_engine)
    offline = "spk_" + "3" * 32
    with world.sessions.begin() as session:
        session.add(AgentNode(node_id=offline, state=NodeIdentityState.ACTIVE))
    now = [datetime.now(UTC)]
    cache = ModelCacheService(
        world.sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: now[0],
    )
    try:
        selector, _digest, path = _prepare_removal_target(
            cache, world.sessions, tmp_path, slug="offline-model", data=b"weights"
        )
        inventory(
            world.sessions,
            NODE,
            now[0],
            [ModelStoreObject(sha256=path.name, bytes=path.stat().st_size)],
        )
        review = cache.review_fleet_model_removal(selector)
        assert review.fleet is not None
        assert review.fleet.nas_remove
        assert not review.fleet.observation_issues
        accepted = cache.remove_fleet_model_selector(
            selector,
            actor="operator",
            request_key=str(uuid4()),
            review_digest=review.review_digest,
        )
        assert accepted.state == LifecycleState.QUEUED
        now[0] += timedelta(seconds=60)
        inventory(world.sessions, NODE, now[0], [])
        for _ in range(6):
            cache.advance_removals()
        result = cache.get_operation(accepted.id)
        assert result.state == LifecycleState.SUCCEEDED, result.last_error
        assert not path.exists()
        submit_model_download(cache, tmp_path)
    finally:
        cache.close()


def test_offline_spark_with_an_installation_of_the_model_blocks_removal(
    postgres_engine, tmp_path: Path
) -> None:
    """Catches removal proceeding while a Spark that may still use the model
    cannot report: its references are unknown."""
    sessions, lifecycle, _, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine, nodes=1, mapping_node_count=1
    )
    first = installed_recipe(
        lifecycle, mapping_id, build_id, nodes, request_id=str(uuid4())
    )
    with sessions() as session:
        installation = session.get(RecipeInstallation, first.owner_id)
        assert installation is not None
        selector = installation.model_content_sha256
        assert selector is not None
    cache = ModelCacheService(
        sessions,
        tmp_path / "nas",
        free_fraction=0,
        fixture_sources=True,
        clock=lambda: NOW + timedelta(seconds=1),
    )
    cache._fleet_uninstaller.lifecycle = lifecycle
    try:
        review = cache.review_fleet_model_removal(selector)
        assert review.fleet is not None
        assert not review.fleet.nas_remove
        assert review.fleet.observation_issues
    finally:
        cache.close()

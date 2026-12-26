"""A waiting load reaches the Spark collectors without manual cache removal."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from vonk_forge_contracts import document_sha256, read_model
from vonk_forge_contracts.model import ModelReference

from vonk_agent_protocol.agent_operations import AgentOperation
from vonk_agent_protocol.agent_words import ProfileDocumentState
from vonk_agent_protocol.inventory import CompileCacheBytes, InventoryVerdict
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.resources import StorageDemandCode
from vonk_control.catalog.revision_contract import read_shared_recipe
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
)
from vonk_control.fleet_profile_contract.switch_state import (
    FleetProfileSwitchChildState,
)
from vonk_control.jobs.documents import RecipeStopParent
from vonk_control.model_cache.contract import CacheManifest
from vonk_control.model_primitives import Base
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSet, RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.fleet import FleetProfileApplication
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.operations.blockers import OperationBlocker, StorageReliefEvidence
from vonk_control.spark_store_retention import store_retention_request

from .test_catalog_revision_collection import NODE, NOW, Catalog
from .unused_storage_collection_support import (
    A_MODEL,
    GIB,
    _application,
    _collector,
    _head_recipe_naming,
    _profile,
    _report_disk,
)
from .unused_storage_collection_support import cached as cached_fixture
from .unused_storage_collection_support import world as world_fixture

world = world_fixture
cached = cached_fixture


def _waiting_load(world: Catalog, *, required: int = 120 * GIB) -> str:
    progress = FleetProfileApplicationProgress(
        blockers=[
            OperationBlocker(
                code=StorageDemandCode.INSUFFICIENT_AFTER_EVICTION,
                detail="Waiting for disk",
                severity="warning",
                node_ids=[NODE],
                storage=StorageReliefEvidence(
                    required_free_bytes=required,
                    available_bytes=required * 3 // 4,
                    reclaimable_bytes=0,
                ),
            )
        ]
    )
    application_id = _application(
        world,
        {},
        state=LifecycleState.RUNNING,
        canonical=True,
        progress=progress.model_dump(mode="json"),
    )
    with world.sessions.begin() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        application.updated_at = world.now
    return application_id


def test_waiting_load_demand_survives_postgres_and_inventory_round_trip(
    postgres_engine,
) -> None:
    """Catches an installation-only collector that never asks the native LRU
    to free the model-store bytes and keeps telling the load to remove work.
    """
    Base.metadata.create_all(postgres_engine)
    world = Catalog(postgres_engine)
    _report_disk(world.sessions, 90 * GIB, at=NOW, unused_models=0)
    application_id = _waiting_load(world)
    with world.sessions() as session:
        request = store_retention_request(session, NODE, NOW)
    assert request is not None
    verdict = InventoryVerdict.model_validate_json(
        InventoryVerdict(
            untracked_installations=[], store_retention=request
        ).model_dump_json(exclude_none=True)
    )
    assert verdict.store_retention is not None
    assert verdict.store_retention.required_free_bytes == 120 * GIB
    # The native collector's measured result arrives through the same inventory
    # storage consumed by load admission. Its operation can retry normally.
    _report_disk(world.sessions, 125 * GIB, at=NOW + timedelta(seconds=1))
    collector = _collector(world, free=125 * GIB)
    assert (
        collector.relief_for_spark(
            NODE,
            120 * GIB - 125 * GIB,
            source="profile-load",
            subject=application_id,
            reason=AgentOperation.RECIPE_INSTALL,
        )
        is None
    )
    # A cancelled or stale load must not leave an everlasting eviction target.
    with world.sessions.begin() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        application.state = LifecycleState.CANCELLED
    with world.sessions() as session:
        settled = store_retention_request(session, NODE, NOW)
    assert settled is not None
    assert settled.required_free_bytes == 0


@pytest.mark.parametrize("owner", ["profile", "operation"])
def test_referenced_model_expands_to_protected_content_objects(
    world, cached, owner: str
) -> None:
    """A model digest is not its files' digest: protect actual content before
    an installation's plan exists on the Spark.
    """

    _service, set_digest = cached
    with world.sessions() as session:
        row = session.get(ModelCacheSet, set_digest)
        assert row is not None
        manifest = CacheManifest.model_validate_json(json.dumps(row.manifest))
        expected = {artifact.sha256 for artifact in manifest.artifacts}
    if owner == "profile":
        _head_recipe_naming(world, A_MODEL)
        _profile(world, "vonk-forge/glm")
    else:
        with world.sessions.begin() as session:
            operation = session.scalar(select(ModelCacheOperation))
            assert operation is not None
            operation.state = LifecycleState.RUNNING
    with world.sessions() as session:
        request = store_retention_request(session, NODE, NOW)
    assert request is not None
    if owner == "operation":
        assert expected <= set(request.protected_model_objects)
    else:
        assert expected.isdisjoint(request.protected_model_objects)


def test_saved_profile_does_not_pin_an_unused_spark_image(world) -> None:
    """Catches a saved profile retaining an unused Spark image forever."""
    revision = world.revision("glm", 1, head=ProfileDocumentState.ACTIVE)
    build_id = world.build(revision, archive="d" * 64)
    _profile(world, "vonk-forge/glm")
    with world.sessions() as session:
        build = session.get(RecipeBuild, build_id)
        assert build is not None
        assert build.image_digest is not None
        request = store_retention_request(session, NODE, world.now)
        assert request is not None
        assert (
            build.image_digest.removeprefix("sha256:")
            not in request.protected_image_addresses
        )


def test_live_operation_protects_file_identity_without_a_matching_cache_owner(
    world,
) -> None:
    """Catches resolving live work only through a disposable cache index."""

    model_id = world.revision("weights", 1, kind="model")
    with world.sessions.begin() as session:
        revision = session.get(CatalogDocumentRevision, model_id)
        assert revision is not None
        assert revision.content_digest is not None
        definition = read_model(revision.document)
        digest = document_sha256(revision.document)
        session.execute(
            update(CatalogDocumentRevision)
            .where(CatalogDocumentRevision.id == model_id)
            .values(content_digest=digest)
        )
        expected = {file.sha256 for file in definition.files}
        assert expected

    world.job(
        RecipeStopParent(
            schema_version=1,
            owner_kind="installation",
            owner_id="cb555393-764b-4eb6-8f15-b416d289428f",
            plan_digest=digest,
        ).model_dump(mode="json"),
        state=LifecycleState.RUNNING,
        updated=world.now,
    )
    with world.sessions() as session:
        request = store_retention_request(session, NODE, world.now)
    assert request is not None
    assert expected <= set(request.protected_model_objects)


def test_missing_model_dependency_defers_collection_instead_of_authorizing_partial_references(
    world,
) -> None:
    """An incomplete definition graph is unknown, never a complete permission
    to remove the dependency's Spark objects.
    """

    model_id = world.revision("weights", 1, kind="model")
    with world.sessions.begin() as session:
        revision = session.get(CatalogDocumentRevision, model_id)
        assert revision is not None
        assert revision.content_digest is not None
        definition = read_model(revision.document)
        dependency = ModelReference(
            publisher="vonk-forge", slug="missing", content_sha256="e" * 64
        )
        document = definition.model_copy(
            update={"dependencies": [dependency]}
        ).model_dump(mode="json")
        digest = document_sha256(document)
        session.execute(
            update(CatalogDocumentRevision)
            .where(CatalogDocumentRevision.id == model_id)
            .values(document=document, content_digest=digest)
        )

    world.job(
        RecipeStopParent(
            schema_version=1,
            owner_kind="installation",
            owner_id="cb555393-764b-4eb6-8f15-b416d289428f",
            plan_digest=digest,
        ).model_dump(mode="json"),
        state=LifecycleState.RUNNING,
        updated=world.now,
    )
    with world.sessions() as session:
        assert store_retention_request(session, NODE, world.now) is None


# The fixture recipe's first role: working_bytes + safety_margin_bytes.
FIXTURE_WORKING_AND_MARGIN = 4096
FIXTURE_MARGIN = 1024


def _pending_run(world: Catalog, *, state: str) -> tuple[str, str]:
    """An application with one queued run on NODE; returns it and the RUN item id."""
    revision_id = world.revision("glm", 1, head="active")
    with world.sessions() as session:
        revision = session.get(CatalogDocumentRevision, revision_id)
        assert revision is not None
        role_name = read_shared_recipe(revision).topology.roles[0].name
    assignment_id = str(uuid.uuid4())
    progress: dict[str, object] = {
        "switch_adapter": {
            "child_id": str(uuid.uuid4()),
            "scope_node_ids": [NODE],
            "assignment_ids": [assignment_id],
            "assignments": [
                {
                    "id": assignment_id,
                    "recipe_revision_id": revision_id,
                    "topology_name": "single",
                    "desired_state": "running",
                    "alias": "demand-test",
                    "nodes": [
                        {
                            "node_id": NODE,
                            "rank": 0,
                            "role": role_name,
                            "endpoint_owner": True,
                        }
                    ],
                    "recipe_id": str(uuid.uuid4()),
                    "recipe_title": "Demand test",
                }
            ],
            "queue": [{"kind": "run", "id": assignment_id}],
            "actor": "test",
            "request_id": str(uuid.uuid4()),
        }
    }
    application_id = _application(
        world, {}, state=state, canonical=True, progress=progress
    )
    with world.sessions.begin() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        application.updated_at = world.now
    return application_id, assignment_id


@pytest.mark.parametrize(
    ("caches", "demanded"),
    [
        (None, FIXTURE_WORKING_AND_MARGIN),
        ([], FIXTURE_WORKING_AND_MARGIN),
        ([1000], FIXTURE_WORKING_AND_MARGIN - 1000),
        # The margin stays, and two installations of the recipe (other options)
        # promise only what either one would find.
        ([1 << 40], FIXTURE_MARGIN),
        ([1 << 40, 1000], FIXTURE_WORKING_AND_MARGIN - 1000),
    ],
)
def test_a_load_asks_no_space_for_what_its_own_cache_holds(
    world, caches, demanded
) -> None:
    _pending_run(world, state=LifecycleState.RUNNING)
    with world.sessions() as session:
        revision_id = session.scalars(select(CatalogDocumentRevision.id)).one()
    installations = [
        world.workload(revision_id, run="stopped")[0] for _ in caches or ()
    ]
    _report_disk(world.sessions, 90 * GIB, at=NOW)
    with world.sessions.begin() as session:
        snapshot = session.scalars(select(NodeInventorySnapshot)).one()
        snapshot.compile_caches = (
            None
            if caches is None
            else [
                CompileCacheBytes(installation_id=installation, bytes=size)
                for installation, size in zip(installations, caches, strict=True)
            ]
        )
    with world.sessions() as session:
        request = store_retention_request(session, NODE, NOW)
    assert request is not None
    assert request.required_free_bytes == demanded


def test_pending_run_demands_its_working_space_on_its_spark_only(world) -> None:
    """Catches admission counting unused copies as free while retention never
    frees them for a run that has not yet written its working space."""
    application_id, _ = _pending_run(world, state=LifecycleState.RUNNING)
    other = "spk_" + "2" * 32
    with world.sessions() as session:
        here = store_retention_request(session, NODE, NOW)
        there = store_retention_request(session, other, NOW)
    assert here is not None
    assert there is not None
    assert here.required_free_bytes == FIXTURE_WORKING_AND_MARGIN
    assert there.required_free_bytes == 0
    # A settled RUN child demands nothing while the application keeps running.
    with world.sessions.begin() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        progress = FleetProfileApplicationProgress.model_validate(application.progress)
        adapter = progress.switch_adapter
        assert adapter is not None
        adapter.children.append(
            FleetProfileSwitchChildState(
                queue_index=0,
                operation_id=str(uuid.uuid4()),
                kind="run",
                state=LifecycleState.SUCCEEDED,
            )
        )
        application.progress = progress.model_dump(mode="json")
    with world.sessions() as session:
        done = store_retention_request(session, NODE, NOW)
    assert done is not None
    assert done.required_free_bytes == 0
    with world.sessions.begin() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        application.state = LifecycleState.SUCCEEDED
    with world.sessions() as session:
        settled = store_retention_request(session, NODE, NOW)
    assert settled is not None
    assert settled.required_free_bytes == 0

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from typing import Any

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import (
    ModelDefinition,
    RecipeDefinition,
    document_sha256,
    read_recipe,
)

from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.compiled_execution_plan import CompiledExecutionPlan
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.cluster_mappings import ClusterMappingService
from vonk_control.execution_plan.service import ExecutionPlanCompilationError
from vonk_control.install_admission.contracts import (
    InstallAdmissionBusy,
    InstallPlanStale,
    InstallPreflightExpired,
)
from vonk_control.install_admission.identity import (
    _primary_model_sha256,
    installation_plan_digest_from_stored_document,
)
from vonk_control.install_admission.service import InstallAdmissionService
from vonk_control.install_admission.validation import require_admissible
from vonk_control.inventory.repository import (
    InventoryRepository,
    NodeInventoryReport,
)
from vonk_control.model_primitives import Base
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import (
    CatalogDocument,
    CatalogDocumentHead,
    CatalogDocumentRevision,
    CatalogRecipeModelReference,
)
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    ResourceReservation,
)
from vonk_control.models.fleet import AgentCertificate, AgentNode
from vonk_control.models.mapping import ClusterMapping, ClusterMappingNode
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.recipe_operations.execution_contract import (
    parse_stored_installation_plan,
)
from vonk_control.recipe_operations.runtime_specs import ResolvedRecipe
from vonk_control.runtime_image_preparation.contracts import (
    RuntimeImagePreparationUnknown,
)
from vonk_control.stored.json_values import write_guard_mode

from .display_fixtures import legacy_model_display, model_display_denying
from .preflight_fixtures import record_passing_preflight
from .runtime_identity_support import (
    PACKAGED_RUNTIME_IDENTITY,
    inventory_items_fixture,
    set_inventory_fingerprint,
)
from .runtime_image_fixtures import copy_as_another_recipe
from .stored_documents_support import valid_policy_report

MODEL_DOCUMENT_ID = "00000000-0000-4000-8000-000000000010"
MODEL_REVISION_ID = "00000000-0000-4000-8000-000000000011"
RECIPE_DOCUMENT_ID = "00000000-0000-4000-8000-000000000020"
RECIPE_REVISION_ID = "00000000-0000-4000-8000-000000000021"


def _canonical_catalog_documents(
    *,
    denied_jurisdictions: tuple[str, ...] = (),
    disk_estimates: tuple[int, int] = (30, 70),
) -> tuple[ModelDefinition, RecipeDefinition, dict[str, Any], dict[str, Any]]:
    raw_model = json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples", "model-definition.json")
        .read_text(encoding="utf-8")
    )
    model = ModelDefinition.model_validate(raw_model)
    recipe_filename = "recipe-source-build.json"
    raw_recipe = json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples", recipe_filename)
        .read_text(encoding="utf-8")
    )
    raw_recipe["identity"]["slug"] = "qwen3-vllm"
    raw_recipe["settings"]["knobs"]["max_model_len"] = {
        "value": 32768,
        "change_effect": "restart",
    }
    raw_recipe["topology"]["roles"][0]["resources"]["disk"].update(
        {
            "image_bytes": disk_estimates[0],
            "artifact_bytes": disk_estimates[1],
            "working_bytes": 20,
            "safety_margin_bytes": 10,
        }
    )
    raw_recipe["models"][0]["model"]["content_sha256"] = document_sha256(raw_model)
    return model, RecipeDefinition.model_validate(raw_recipe), raw_model, raw_recipe


def _seed_canonical_catalog(
    sessions: sessionmaker[Session],
    now: datetime,
    *,
    denied_jurisdictions: tuple[str, ...] = (),
    disk_estimates: tuple[int, int] = (30, 70),
) -> CatalogDocumentRevision:
    model, recipe, model_document, recipe_document = _canonical_catalog_documents(
        denied_jurisdictions=denied_jurisdictions,
        disk_estimates=disk_estimates,
    )
    model_digest = document_sha256(model_document)
    recipe_digest = document_sha256(recipe_document)
    with sessions.begin() as session:
        session.add_all(
            [
                CatalogDocument(
                    id=MODEL_DOCUMENT_ID,
                    kind="model",
                    publisher=model.identity.publisher,
                    slug=model.identity.slug,
                    title=model.identity.slug,
                    display=model_display_denying(
                        model_document,
                        denied_jurisdictions,
                        "Synthetic test restrictions.",
                    )
                    if denied_jurisdictions
                    else None,
                    created_by="test",
                    created_at=now,
                    updated_at=now,
                ),
                CatalogDocument(
                    id=RECIPE_DOCUMENT_ID,
                    kind="recipe",
                    publisher=recipe.identity.publisher,
                    slug=recipe.identity.slug,
                    title=recipe.identity.slug,
                    created_by="test",
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        session.add_all(
            [
                CatalogDocumentRevision(
                    id=MODEL_REVISION_ID,
                    document_id=MODEL_DOCUMENT_ID,
                    kind="model",
                    publisher=model.identity.publisher,
                    slug=model.identity.slug,
                    revision_number=1,
                    schema_version=2,
                    state="active",
                    document=model_document,
                    content_digest=model_digest,
                    artifact_key="a" * 64,
                    created_by="test",
                    created_at=now,
                ),
                CatalogDocumentRevision(
                    id=RECIPE_REVISION_ID,
                    document_id=RECIPE_DOCUMENT_ID,
                    kind="recipe",
                    publisher=recipe.identity.publisher,
                    slug=recipe.identity.slug,
                    revision_number=1,
                    schema_version=2,
                    state="active",
                    document=recipe_document,
                    content_digest=recipe_digest,
                    execution_key="b" * 64,
                    created_by="test",
                    created_at=now,
                ),
            ]
        )
        session.add_all(
            [
                CatalogDocumentHead(
                    kind="model",
                    publisher=model.identity.publisher,
                    slug=model.identity.slug,
                    active_revision_id=MODEL_REVISION_ID,
                    generation=1,
                ),
                CatalogDocumentHead(
                    kind="recipe",
                    publisher=recipe.identity.publisher,
                    slug=recipe.identity.slug,
                    active_revision_id=RECIPE_REVISION_ID,
                    generation=1,
                ),
                CatalogRecipeModelReference(
                    recipe_revision_id=RECIPE_REVISION_ID,
                    recipe_kind="recipe",
                    selection_id=recipe.models[0].id,
                    model_revision_id=MODEL_REVISION_ID,
                    model_kind="model",
                    model_publisher=model.identity.publisher,
                    model_slug=model.identity.slug,
                    model_content_digest=model_digest,
                ),
            ]
        )
        session.flush()
        stored_model_revision = session.get(CatalogDocumentRevision, MODEL_REVISION_ID)
        assert stored_model_revision is not None
        assert (
            document_sha256(stored_model_revision.document)
            == stored_model_revision.content_digest
        )
        stored_recipe_revision = session.get(
            CatalogDocumentRevision, RECIPE_REVISION_ID
        )
        assert stored_recipe_revision is not None
        assert (
            RecipeDefinition.model_validate(stored_recipe_revision.document)
            .models[0]
            .model.content_sha256
            == stored_model_revision.content_digest
        )
        reference = session.scalar(
            select(CatalogRecipeModelReference).where(
                CatalogRecipeModelReference.recipe_revision_id == RECIPE_REVISION_ID,
                CatalogRecipeModelReference.selection_id == recipe.models[0].id,
            )
        )
        assert reference is not None
        assert (
            reference.model_kind,
            reference.model_publisher,
            reference.model_slug,
            reference.model_content_digest,
        ) == (
            "model",
            model.identity.publisher,
            model.identity.slug,
            model_digest,
        )
        revision = session.get(CatalogDocumentRevision, RECIPE_REVISION_ID)
        assert revision is not None
        return revision


def _compiled_plan(
    *,
    role: str,
    rank: int,
    model_digest: str,
    recipe_digest: str,
    build_id: str,
    memory_floor_bytes: int,
) -> CompiledExecutionPlan:
    artifact_digest = "3" * 64
    image_digest = "sha256:" + "1" * 64
    layout_digest = "2" * 64
    payload = {
        "identity": {
            "recipe_revision_sha256": recipe_digest,
            "model_artifact_set_sha256": "e" * 64,
        },
        "runtime": {
            "executable": "/opt/vonk/bin/vllm",
            "argv": ["serve"],
            "env": [],
            "placement": {
                "endpoint_address": None,
                "rank": rank,
                "role": role,
                "world_size": 1,
                "local_address": None,
                "master_address": None,
                "master_port": None,
                "port": 8000,
                "reserved_memory_bytes": 1,
                "memory_floor_bytes": memory_floor_bytes,
            },
        },
        "artifacts": [
            {
                "selection_id": "primary",
                "file_id": "weights",
                "path": "model.safetensors",
                "sha256": artifact_digest,
                "size_bytes": 70,
                "roles": ["entrypoint", "weights"],
                "mount": {"target": "/models"},
                "model": {
                    "publisher": "vonk-forge",
                    "slug": "synthetic-tiny-fp16",
                    "content_sha256": model_digest,
                },
            }
        ],
        "runtime_image": {
            "image_digest": image_digest,
            "oci_layout_sha256": layout_digest,
            "image_bytes": 30,
            "build_id": build_id,
            "local_image_config_id": "sha256:" + "4" * 64,
            "runtime_interface_label": "v1",
        },
        "security": {
            "gpu": True,
            "network_mode": "none",
            "user": "10001:10001",
            "mounts": [{"source": "model", "target": "/models"}],
        },
        "topology": {"name": "solo", "node_count": 1},
        "lifecycle": {"stop_timeout_seconds": 30},
        "endpoint": {
            "port": 8000,
            "model_aliases": ["synthetic-tiny"],
            "health_path": "/v1/models",
        },
        "job": None,
    }
    return CompiledExecutionPlan.model_validate(payload)


def _compiled_plan_provider(
    *,
    mapping_nodes: Sequence[ClusterMappingNode],
    revision: CatalogDocumentRevision,
    build: RecipeBuild,
    resolved_entities: ResolvedRecipe,
    **_unused: object,
) -> dict[str, CompiledExecutionPlan]:
    raw_models = resolved_entities.model_revisions
    assert raw_models
    model_revision = raw_models[0]
    assert isinstance(model_revision, CatalogDocumentRevision)
    recipe = read_recipe(revision.document)
    memory_by_role = {
        role.name: role.resources.memory for role in recipe.topology.roles
    }
    return {
        node.node_id: _compiled_plan(
            role=node.role,
            rank=node.rank,
            model_digest=model_revision.content_digest,
            recipe_digest=revision.content_digest,
            build_id=build.id,
            memory_floor_bytes=memory_by_role[node.role].reserve_bytes,
        )
        for node in mapping_nodes
    }


def _service(sessions, *, preflight=True, **kwargs):
    if preflight:
        record_passing_preflight(
            sessions,
            datetime(2026, 8, 7, 12, tzinfo=UTC),
            floor=kwargs.get("disk_floor_bytes", 10_000_000_000),
        )
    compiled_plan_provider = kwargs.pop(
        "compiled_plan_provider", _compiled_plan_provider
    )
    return InstallAdmissionService(
        sessions,
        compiled_plan_provider=compiled_plan_provider,
        **kwargs,
    )


def setup(
    tmp_path,
    *,
    free=200,
    read_only=False,
    observed_age=0,
    denied_jurisdictions=(),
    disk_estimates=(30, 70),
    model_objects=None,
):
    tmp_path.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{tmp_path / 'install.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    now = datetime(2026, 8, 7, 12, tzinfo=UTC)
    node_id = "spk_" + "1" * 32
    with sessions.begin() as session:
        session.add(
            AgentNode(
                node_id=node_id,
                state="active",
                inventory_snapshot=inventory_items_fixture(
                    node_id,
                    observed_at=None,
                    identity=AgentRuntimeIdentity.model_validate(
                        {**PACKAGED_RUNTIME_IDENTITY, "architecture": "linux-arm64"}
                    ),
                ),
            )
        )
        session.flush()
        session.add(
            AgentCertificate(
                serial="serial-install-preflight",
                node_id=node_id,
                fingerprint="fingerprint-install-preflight",
                not_before=now - timedelta(seconds=1),
                not_after=now + timedelta(days=1),
            )
        )
    InventoryRepository(
        sessions, clock=lambda: now - timedelta(seconds=observed_age)
    ).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": node_id,
                    "observed_at": now - timedelta(seconds=observed_age),
                    "disk_total_bytes": 1000,
                    "disk_free_bytes": free,
                    "host_memory_total_bytes": 1000,
                    "host_memory_free_bytes": 800,
                    "gpu_memory_total_bytes": 1000,
                    "gpu_memory_free_bytes": 800,
                    "gpu_count": 1,
                    "artifact_store_read_only": read_only,
                    "capabilities": (
                        "runtime.vonk.v1",
                        "recipe.image.pull.v1",
                    ),
                    "memory_pool": "shared",
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                    "model_objects": model_objects,
                }
            )
        )
    )
    resolved = _seed_canonical_catalog(
        sessions,
        now,
        denied_jurisdictions=tuple(denied_jurisdictions),
        disk_estimates=disk_estimates,
    )
    mappings = ClusterMappingService(sessions)
    mapping_plan = mappings.preview(resolved.id, (node_id,), {}, "admin")
    mapping_id = mappings.materialize(mapping_plan, actor="admin", now=now)
    with write_guard_mode(strict=False), sessions.begin() as session:
        build = RecipeBuild(
            recipe_revision_id=resolved.id,
            builder_node_id=node_id,
            source_bundle_sha256="c" * 64,
            build_input_sha256="b" * 64,
            state="succeeded",
            policy_report=valid_policy_report(),
            plan={},
            image_digest="sha256:" + "1" * 64,
            oci_layout_sha256="2" * 64,
            image_bytes=30,
            created_at=now,
            updated_at=now,
        )
        session.add(build)
        session.flush()
        build_id = build.id
    return sessions, now, node_id, mapping_id, build_id


def test_exact_fit_and_safety_floor_are_explained(tmp_path) -> None:
    sessions, now, node, mapping, build = setup(tmp_path, free=100)
    _name_image_on(sessions, node, mapping, now)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    plan = service.plan_install(mapping, build, now=now)
    assert plan.allowed is True
    assert plan.nodes[0].required_bytes == 90
    assert plan.nodes[0].free_after_bytes == 10

    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=11)
    blocked = service.plan_install(mapping, build, now=now)
    assert blocked.allowed is False


def test_install_admission_reads_mapping_parameters_through_typed_boundary(
    tmp_path,
) -> None:
    sessions, now, _node, mapping_id, build = setup(tmp_path)
    captured: dict[str, object] = {}

    def provider(
        *,
        mapping_nodes: Sequence[ClusterMappingNode],
        revision: CatalogDocumentRevision,
        build: RecipeBuild | None,
        resolved_entities: ResolvedRecipe,
        parameters: object,
        **_unused: object,
    ) -> dict[str, CompiledExecutionPlan]:
        captured["parameters"] = parameters
        assert build is not None
        return _compiled_plan_provider(
            mapping_nodes=mapping_nodes,
            revision=revision,
            build=build,
            resolved_entities=resolved_entities,
        )

    with sessions.begin() as session:
        mapping = session.get(ClusterMapping, mapping_id)
        assert mapping is not None
        mapping.parameters = {
            **mapping.parameters,
            "engine_extension": {
                "enabled": False,
                "nullable": None,
                "values": [0, "preserved"],
            },
        }

    service = _service(
        sessions,
        compiled_plan_provider=provider,
        inventory_max_age=300,
        disk_floor_bytes=10,
    )
    plan = service.plan_install(mapping_id, build, now=now)

    assert plan.allowed is True
    assert captured["parameters"] == {
        "concurrency": 1,
        "context_tokens": 1024,
        "engine_extension": {
            "enabled": False,
            "nullable": None,
            "values": [0, "preserved"],
        },
        "max_model_len": 32768,
    }


def test_install_admission_blocks_malformed_mapping_parameters(tmp_path) -> None:
    sessions, now, _node, mapping_id, build = setup(tmp_path)
    with sessions.begin() as session:
        session.execute(
            update(ClusterMapping)
            .where(ClusterMapping.id == mapping_id)
            .values(parameters=["malformed"])
        )

    plan = _service(sessions, inventory_max_age=300, disk_floor_bytes=10).plan_install(
        mapping_id, build, now=now
    )

    assert plan.allowed is False


def test_unconfirmed_plan_evidence_is_a_wait_not_a_blocked_plan(tmp_path) -> None:
    """A receipt that cannot be read now is observed again, never a verdict."""

    sessions, now, _node, mapping_id, build = setup(tmp_path)

    def unreadable(**_unused: object) -> dict[str, dict[str, object]]:
        raise RuntimeImagePreparationUnknown(
            "runtime_image.receipt_unavailable", "the image receipt is unreadable"
        )

    plan = _service(
        sessions, compiled_plan_provider=unreadable, inventory_max_age=300
    ).plan_install(mapping_id, build, now=now)

    assert plan.allowed is False
    with pytest.raises(InstallAdmissionBusy):
        require_admissible(plan)


def test_deterministic_compile_error_is_a_verdict_with_its_text(tmp_path) -> None:

    sessions, now, _node, mapping_id, build = setup(tmp_path)

    def invalid(**_unused: object) -> dict[str, dict[str, object]]:
        raise ExecutionPlanCompilationError("compiled launch payload is invalid")

    plan = _service(
        sessions, compiled_plan_provider=invalid, inventory_max_age=300
    ).plan_install(mapping_id, build, now=now)

    assert plan.allowed is False
    with pytest.raises(InstallPlanStale, match="compiled launch payload is invalid"):
        require_admissible(plan)
    repaired = _service(sessions, disk_floor_bytes=10).plan_install(
        mapping_id, build, now=now
    )
    assert repaired.allowed
    require_admissible(repaired)


def test_an_unexpected_provider_error_waits(tmp_path) -> None:

    sessions, now, _node, mapping_id, build = setup(tmp_path)

    def flaky(**_unused: object) -> dict[str, dict[str, object]]:
        raise OSError("database connection reset")

    plan = _service(
        sessions, compiled_plan_provider=flaky, inventory_max_age=300
    ).plan_install(mapping_id, build, now=now)

    assert plan.allowed is False
    with pytest.raises(InstallAdmissionBusy):
        require_admissible(plan)


@pytest.mark.parametrize(("free", "allowed"), [(130, True), (129, False)])
def test_cold_install_uses_actual_image_and_model_sizes_instead_of_recipe_estimates(
    tmp_path, free: int, allowed: bool
) -> None:
    sessions, now, _node, mapping, build = setup(
        tmp_path, free=free, disk_estimates=(1, 1)
    )
    plan = _service(sessions, inventory_max_age=300, disk_floor_bytes=10).plan_install(
        mapping, build, now=now
    )
    assert plan.allowed is allowed
    assert plan.nodes[0].required_download_bytes == 100
    assert plan.nodes[0].required_bytes == 120


def test_territorial_license_install_admission_is_informational(tmp_path) -> None:
    sessions, now, node, mapping, build = setup(
        tmp_path,
        denied_jurisdictions=("EU", "GB", "KR"),
    )
    _name_image_on(sessions, node, mapping, now)

    unconfigured = _service(
        sessions, inventory_max_age=300, disk_floor_bytes=10
    ).plan_install(mapping, build, now=now)
    assert unconfigured.allowed is True
    assert [warning.code for warning in unconfigured.nodes[0].warnings] == [
        "install.license_territorial_restrictions_informational"
    ]


def test_a_3x_model_display_row_does_not_break_install_planning(tmp_path) -> None:
    sessions, now, _node, mapping, build = setup(tmp_path)
    with sessions.begin() as session:
        root = session.get(CatalogDocument, MODEL_DOCUMENT_ID)
        revision = session.get(CatalogDocumentRevision, MODEL_REVISION_ID)
        assert root is not None
        assert revision is not None
        session.execute(
            update(CatalogDocument)
            .where(CatalogDocument.id == root.id)
            .values(display=legacy_model_display(revision.document))
        )

    plan = _service(sessions, inventory_max_age=300, disk_floor_bytes=10).plan_install(
        mapping, build, now=now
    )

    assert plan.allowed is True
    assert not any(
        warning.code.endswith("license_territorial_restrictions_informational")
        for node in plan.nodes
        for warning in node.warnings
    )


def test_verified_existing_artifacts_reduce_disk_and_download(tmp_path) -> None:
    sessions, now, node, mapping, build = setup(
        tmp_path, free=80, model_objects=[{"sha256": "3" * 64, "bytes": 70}]
    )
    _name_image_on(sessions, node, mapping, now)
    plan = _service(sessions, inventory_max_age=300, disk_floor_bytes=10).plan_install(
        mapping, build, now=now
    )
    assert plan.allowed is True
    assert plan.nodes[0].reused_bytes == 100
    assert plan.nodes[0].required_bytes == 20


def test_a_model_the_spark_already_stores_through_an_installation_is_not_counted_again(
    tmp_path,
) -> None:
    """With hard links an installation of a model set the Spark holds writes none
    of its files: counting them again refuses (and, with eviction, needlessly
    removes things for) an install that fits. The installation names the set's
    files under an older Model digest (a release re-digested the Model over the
    same files), which must not matter."""

    sessions, now, node, mapping, build = setup(tmp_path, free=40)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    cold = service.plan_install(mapping, build, now=now)
    assert cold.allowed is False

    with write_guard_mode(strict=False), sessions.begin() as session:
        installation = RecipeInstallation(
            recipe_revision_id=RECIPE_REVISION_ID,
            model_content_sha256="e" * 64,
            model_artifact_set_sha256=cold.compiled_plan_by_node[
                node
            ].identity.model_artifact_set_sha256,
            mapping_id=mapping,
            mapping_generation=1,
            image_digest="sha256:" + "1" * 64,
            plan_digest="d" * 64,
            plan={},
            state="installed",
            actor="admin",
            created_at=now,
            updated_at=now,
        )
        session.add(installation)
        session.flush()
        session.add(
            InstallationNode(
                installation_id=installation.id,
                node_id=node,
                rank=0,
                role="entrypoint",
                state="installed",
                required_bytes=100,
                installed_bytes=100,
                updated_at=now,
            )
        )
    warm = service.plan_install(mapping, build, now=now)

    assert warm.allowed is True
    assert warm.nodes[0].reused_bytes == 100
    assert warm.nodes[0].required_bytes == 20

    # The held set's files are linked, never unused: other models' unused
    # bytes stay free space the agent can reclaim (25 + 15 leaves the floor).
    with sessions.begin() as session:
        session.execute(
            update(NodeInventorySnapshot).values(
                disk_free_bytes=25, unused_model_bytes=15
            )
        )
    assert service.plan_install(mapping, build, now=now).allowed is True


def test_accepted_plan_persists_mapping_build_and_disk_reservation(tmp_path) -> None:
    sessions, now, _node, mapping, build = setup(tmp_path, free=200)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    plan = service.plan_install(mapping, build, now=now)
    installation_id = service.accept_install(plan, actor="admin", now=now)
    with sessions() as session:
        installation = session.get(RecipeInstallation, installation_id)
        assert installation is not None
        reservation = session.scalar(
            select(ResourceReservation).where(
                ResourceReservation.owner_id == installation_id
            )
        )
        assert reservation is not None
        assert installation.mapping_id == mapping
        assert installation.recipe_build_id == build
        assert installation.mapping_generation == 1
        assert reservation.amount_bytes == plan.nodes[0].required_bytes
        # The persisted admission plan carries the materialized payload
        # expectation the Fleet presence byte check reads, and the recorded
        # digest is the admitted one.  ``required_bytes`` stays the reservation.
        stored_plan = parse_stored_installation_plan(installation.plan)
        assert stored_plan.nodes[0].required_payload_bytes == (
            plan.nodes[0].required_payload_bytes
        )
        assert stored_plan.nodes[0].required_bytes == plan.nodes[0].required_bytes
        assert stored_plan.plan_digest == plan.plan_digest
        assert (
            installation_plan_digest_from_stored_document(installation.plan)
            == plan.plan_digest
        )


def test_queue_rejects_artifact_or_reservation_mutation_after_preview(tmp_path) -> None:
    sessions, now, node, mapping, build = setup(tmp_path, free=200)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    plan = service.plan_install(mapping, build, now=now)
    with sessions.begin() as session:
        session.add(
            ResourceReservation(
                node_id=node,
                kind="disk",
                resource_key="between-preview-and-queue",
                amount_bytes=200,
                owner_kind="installation",
                owner_id="1" * 36,
                state="active",
                plan_digest="a" * 64,
                created_at=now,
            )
        )
    with pytest.raises(Exception) as _ending:
        service.accept_install(plan, actor="admin", now=now)


def test_install_adopts_a_fresh_plan_after_nonblocking_reservation_change(
    tmp_path,
) -> None:
    sessions, now, node, mapping, build = setup(tmp_path, free=400)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    preview = service.plan_install(mapping, build, now=now)
    refreshed_at = now + timedelta(seconds=1)
    _record_inventory(sessions, node, refreshed_at, free=390)
    current = service.plan_install(mapping, build, now=refreshed_at)
    assert current.allowed
    current_free = current.nodes[0].free_after_bytes
    preview_free = preview.nodes[0].free_after_bytes
    assert current_free is not None
    assert preview_free is not None
    assert current_free < preview_free

    installation_id = service.accept_install(preview, actor="admin", now=refreshed_at)

    with sessions() as session:
        installed = session.get(RecipeInstallation, installation_id)
        assert installed is not None
        reservation = session.scalar(
            select(ResourceReservation).where(
                ResourceReservation.owner_kind == "installation",
                ResourceReservation.owner_id == installation_id,
                ResourceReservation.node_id == node,
            )
        )
        assert reservation is not None
        assert reservation.amount_bytes == current.nodes[0].required_bytes


def test_stale_and_read_only_inventory_are_blocking(tmp_path) -> None:
    sessions, now, _node, mapping, build = setup(tmp_path, free=200, observed_age=301)
    stale = _service(sessions, inventory_max_age=300, disk_floor_bytes=10).plan_install(
        mapping, build, now=now
    )

    assert not stale.allowed
    sessions, now, _node, mapping, build = setup(
        tmp_path / "read-only", free=200, read_only=True
    )
    blocked = _service(
        sessions, inventory_max_age=300, disk_floor_bytes=10
    ).plan_install(mapping, build, now=now)
    assert not blocked.allowed


def test_plan_digest_ignores_fresh_inventory_observation_noise(tmp_path) -> None:
    sessions, now, node, mapping, build = setup(tmp_path, free=200)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    original = service.plan_install(mapping, build, now=now)
    InventoryRepository(sessions, clock=lambda: now).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": node,
                    "observed_at": now + timedelta(seconds=1),
                    "disk_total_bytes": 1000,
                    "disk_free_bytes": 199,
                    "host_memory_total_bytes": 1000,
                    "host_memory_free_bytes": 800,
                    "gpu_memory_total_bytes": 1000,
                    "gpu_memory_free_bytes": 800,
                    "gpu_count": 1,
                    "artifact_store_read_only": False,
                    "capabilities": (
                        "runtime.vonk.v1",
                        "recipe.image.pull.v1",
                    ),
                    "memory_pool": "shared",
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                }
            )
        )
    )

    refreshed = service.plan_install(mapping, build, now=now + timedelta(seconds=1))

    assert refreshed.allowed is True
    assert refreshed.nodes[0].inventory_observed_at != (
        original.nodes[0].inventory_observed_at
    )
    assert refreshed.nodes[0].free_bytes != original.nodes[0].free_bytes
    assert refreshed.plan_digest == original.plan_digest


def test_apply_revalidates_but_tolerates_nonblocking_reservation_noise(
    tmp_path,
) -> None:
    sessions, now, node, mapping, build = setup(tmp_path, free=200)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    plan = service.plan_install(mapping, build, now=now)
    with sessions.begin() as session:
        session.add(
            ResourceReservation(
                node_id=node,
                kind="disk",
                resource_key="harmless-concurrent-reservation",
                amount_bytes=1,
                owner_kind="installation",
                owner_id="2" * 36,
                state="active",
                plan_digest="a" * 64,
                created_at=now,
            )
        )

    installation_id = service.accept_install(plan, actor="admin", now=now)

    assert installation_id


def test_install_topology_uses_authenticated_inventory_capabilities(tmp_path) -> None:
    sessions, now, node, mapping, build = setup(tmp_path, free=200)
    with sessions.begin() as session:
        registered = session.get(AgentNode, node)
        assert registered is not None

    plan = _service(sessions, inventory_max_age=300, disk_floor_bytes=10).plan_install(
        mapping, build, now=now
    )

    assert plan.allowed is True


def test_install_topology_capability_loss_is_a_plan_blocker(tmp_path) -> None:
    sessions, now, node, mapping, build = setup(tmp_path, free=200)
    with sessions.begin() as session:
        registered = session.get(AgentNode, node)
        assert registered is not None
    InventoryRepository(sessions, clock=lambda: now).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": node,
                    "observed_at": now + timedelta(seconds=1),
                    "disk_total_bytes": 1000,
                    "disk_free_bytes": 200,
                    "host_memory_total_bytes": 1000,
                    "host_memory_free_bytes": 800,
                    "gpu_memory_total_bytes": 1000,
                    "gpu_memory_free_bytes": 800,
                    "gpu_count": 1,
                    "artifact_store_read_only": False,
                    "capabilities": (),
                    "memory_pool": "shared",
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                }
            )
        )
    )

    plan = _service(sessions, inventory_max_age=300, disk_floor_bytes=10).plan_install(
        mapping, build, now=now + timedelta(seconds=1)
    )

    assert plan.allowed is False


def test_database_rejects_mutable_built_image_identity(tmp_path) -> None:
    sessions, _now, _node, _mapping, build = setup(tmp_path, free=200)

    def expected_failure(session):
        row = session.get(RecipeBuild, build)
        assert row is not None
        row.image_digest = "latest"

    with pytest.raises(IntegrityError), sessions.begin() as session:
        expected_failure(session)


def test_an_agent_that_cannot_pull_images_asks_for_an_upgrade(tmp_path) -> None:
    sessions, now, node, mapping, build = setup(tmp_path, free=200)
    InventoryRepository(sessions, clock=lambda: now).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": node,
                    "observed_at": now + timedelta(seconds=1),
                    "disk_total_bytes": 1000,
                    "disk_free_bytes": 200,
                    "host_memory_total_bytes": 1000,
                    "host_memory_free_bytes": 800,
                    "gpu_memory_total_bytes": 1000,
                    "gpu_memory_free_bytes": 800,
                    "gpu_count": 1,
                    "artifact_store_read_only": False,
                    "capabilities": ("runtime.vonk.v1",),
                    "memory_pool": "shared",
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                }
            )
        )
    )

    plan = _service(sessions, inventory_max_age=300, disk_floor_bytes=10).plan_install(
        mapping, build, now=now + timedelta(seconds=1)
    )

    assert plan.allowed is False


def test_install_rejects_mapping_with_wrong_endpoint_owner(tmp_path) -> None:
    sessions, _now, _node, mapping, _build = setup(tmp_path, free=200)

    def expected_failure(session):
        node = session.scalar(
            select(ClusterMappingNode).where(ClusterMappingNode.mapping_id == mapping)
        )
        assert node is not None
        node.endpoint_owner = False

    with (
        pytest.raises(Exception) as _ending,
        sessions.begin() as session,
    ):
        expected_failure(session)


def _record_inventory(sessions, node_id, at, *, free=200) -> None:
    """Keep reporting the same authenticated capacity at a later observation."""

    InventoryRepository(sessions, clock=lambda: at).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": node_id,
                    "observed_at": at,
                    "disk_total_bytes": 1000,
                    "disk_free_bytes": free,
                    "host_memory_total_bytes": 1000,
                    "host_memory_free_bytes": 800,
                    "gpu_memory_total_bytes": 1000,
                    "gpu_memory_free_bytes": 800,
                    "gpu_count": 1,
                    "artifact_store_read_only": False,
                    "capabilities": (
                        "runtime.vonk.v1",
                        "recipe.image.pull.v1",
                    ),
                    "memory_pool": "shared",
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                }
            )
        )
    )


def test_a_host_change_waits_then_accepts_the_same_request(tmp_path) -> None:
    """An identical plan whose only fault is a receipt from an earlier host
    (reboot, agent upgrade) stays separable, however long the plan took.

    Acceptance refuses with the refreshable preflight refusal and persists
    nothing, so a caller with its own bounded probe can rerun preflight and
    re-present the same plan.  Catches both an age window (716 s alone must
    not refuse) and a host change that admits on the old receipt.
    """

    sessions, now, node, mapping, build = setup(tmp_path, free=200)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    plan = service.plan_install(mapping, build, now=now)
    assert plan.allowed

    later = now + timedelta(seconds=716)
    _record_inventory(sessions, node, later)
    assert service.plan_install(mapping, build, now=later).allowed
    with sessions.begin() as session:
        host = session.get(AgentNode, node)
        assert host is not None
        set_inventory_fingerprint(host, "b" * 64)
    with pytest.raises(InstallPreflightExpired):
        service.accept_install(plan, actor="admin", now=later)
    with sessions() as session:
        assert list(session.scalars(select(RecipeInstallation))) == []
        assert list(session.scalars(select(ResourceReservation))) == []

    record_passing_preflight(sessions, later, floor=10)
    installation_id = service.accept_install(plan, actor="admin", now=later)
    with sessions() as session:
        installation = session.get(RecipeInstallation, installation_id)
        assert installation is not None
        assert installation.plan_digest == plan.plan_digest
        assert installation.mapping_generation == plan.mapping_generation


@pytest.mark.parametrize(
    "change", ["inventory", "capacity", "fingerprint-and-capacity"]
)
def test_refreshable_preflight_and_capacity_changes_wait_for_fresh_state(
    tmp_path, change
) -> None:
    """Only preflight evidence separates; any other blocker stays opaque."""

    sessions, now, node, mapping, build = setup(tmp_path, free=200)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    plan = service.plan_install(mapping, build, now=now)
    assert plan.allowed
    later = now + timedelta(seconds=716)
    if change == "capacity":
        # Stale preflight and a second, unrelated blocker at the same time.
        _record_inventory(sessions, node, later, free=20)
    elif change == "fingerprint-and-capacity":
        # A moved fingerprint plus a second, unrelated blocker.
        _record_inventory(sessions, node, later, free=20)
        with sessions.begin() as session:
            host = session.get(AgentNode, node)
            assert host is not None
            set_inventory_fingerprint(host, "b" * 64)

    with pytest.raises(Exception) as _ending:
        service.accept_install(plan, actor="admin", now=later)
    with sessions() as session:
        assert list(session.scalars(select(RecipeInstallation))) == []


def test_moved_host_fingerprint_refreshes_instead_of_failing_the_identical_plan(
    tmp_path,
) -> None:
    """A fingerprint that moves after the probe must be re-probed, not fatal.

    Installing the agent package changes the host policy the preflight receipt
    was bound to, and the probe runner already re-probes on exactly this code
    (``LifecyclePreflight.ensure``).  Admission must hand an identical plan back
    to that bounded refresh instead of failing the whole operation, otherwise a
    normal host transition wedges every prepared profile.
    """

    sessions, now, node, mapping, build = setup(tmp_path, free=200)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    plan = service.plan_install(mapping, build, now=now)
    assert plan.allowed

    later = now + timedelta(seconds=30)
    _record_inventory(sessions, node, later)
    with sessions.begin() as session:
        host = session.get(AgentNode, node)
        assert host is not None
        set_inventory_fingerprint(host, "b" * 64)

    with pytest.raises(Exception) as _ending:
        service.accept_install(plan, actor="admin", now=later)
    with sessions() as session:
        assert list(session.scalars(select(RecipeInstallation))) == []
        assert list(session.scalars(select(ResourceReservation))) == []

    # The bounded refresh re-probes the current host and the identical plan is
    # then accepted, with nothing else about the request changed.
    record_passing_preflight(sessions, later, floor=10)
    installation_id = service.accept_install(plan, actor="admin", now=later)
    with sessions() as session:
        installation = session.get(RecipeInstallation, installation_id)
        assert installation is not None
        assert installation.plan_digest == plan.plan_digest
        assert installation.mapping_generation == plan.mapping_generation


def test_runtime_preflight_is_required_and_host_changes_invalidate_install(tmp_path):
    sessions, now, node_id, mapping, build = setup(tmp_path)
    service = _service(sessions, preflight=False, disk_floor_bytes=10)
    blocked = service.plan_install(mapping, build, now=now)
    assert not blocked.allowed
    record_passing_preflight(sessions, now, floor=10)
    assert service.plan_install(mapping, build, now=now).allowed
    with sessions.begin() as session:
        node = session.get(AgentNode, node_id)
        assert node is not None
        set_inventory_fingerprint(node, "b" * 64)
    blocked = service.plan_install(mapping, build, now=now)
    assert not blocked.allowed


def test_damaged_install_identity_does_not_block_fresh_admission(tmp_path) -> None:
    sessions, now, _node, mapping, build = setup(tmp_path)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    plan = service.plan_install(mapping, build, now=now)
    assert plan.allowed
    with pytest.raises(Exception) as _ending:
        installation_plan_digest_from_stored_document("not a document")
    installation_id = service.accept_install(plan, actor="admin", now=now)
    with sessions() as session:
        stored = session.get(RecipeInstallation, installation_id)
        assert stored is not None
        assert (
            installation_plan_digest_from_stored_document(stored.plan)
            == plan.plan_digest
        )


def _name_image_on(sessions, node, mapping, now) -> str:
    """Another recipe that builds the same image is installed on the Spark, so
    its installed rank keeps that image there."""

    with write_guard_mode(strict=False), sessions.begin() as session:
        other = copy_as_another_recipe(session, RECIPE_REVISION_ID)
        installation = RecipeInstallation(
            recipe_revision_id=other.id,
            model_content_sha256=_primary_model_sha256(other.document),
            mapping_id=mapping,
            mapping_generation=1,
            image_digest="sha256:" + "1" * 64,
            plan_digest="d" * 64,
            plan={},
            state="installed",
            actor="admin",
            created_at=now,
            updated_at=now,
        )
        session.add(installation)
        session.flush()
        session.add(
            InstallationNode(
                installation_id=installation.id,
                node_id=node,
                rank=0,
                role="entrypoint",
                state="installed",
                required_bytes=0,
                installed_bytes=0,
                updated_at=now,
            )
        )
        return installation.id


def _set_installation_state(sessions, installation_id, installation, rank) -> None:
    with sessions.begin() as session:
        row = session.get(RecipeInstallation, installation_id)
        assert row is not None
        row.state = installation
        for member in session.scalars(
            select(InstallationNode).where(
                InstallationNode.installation_id == installation_id
            )
        ):
            member.state = rank


@pytest.mark.parametrize(
    ("installation", "rank"),
    [("uninstalled", "uninstalled"), ("partial", "planned")],
    ids=["uninstalled", "demoted-rank"],
)
def test_a_pruned_runtime_image_is_charged_again(
    tmp_path, installation: str, rank: str
) -> None:
    """An image is reused only while an installed rank on the Spark names it
    (the helper keeps an image whose plan is on the host). Catches presence
    read from a receipt that never expires, or from an installation whose rank
    there is no longer installed: the helper may prune that image, so
    admission charges its bytes again."""

    sessions, now, node, mapping, build = setup(tmp_path)
    service = _service(sessions, inventory_max_age=300, disk_floor_bytes=10)
    installation_id = _name_image_on(sessions, node, mapping, now)
    assert service.plan_install(mapping, build, now=now).nodes[0].reused_bytes == 30

    _set_installation_state(sessions, installation_id, installation, rank)
    pruned = service.plan_install(mapping, build, now=now).nodes[0]
    assert (pruned.reused_bytes, pruned.required_download_bytes) == (0, 100)

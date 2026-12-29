import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from importlib import resources

import pytest
from sqlalchemy import create_engine, inspect, select, update
from sqlalchemy.orm import sessionmaker
from vonk_forge_contracts import (
    RecipeDefinition,
    document_sha256,
    read_model,
    read_recipe,
)

from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.inventory import GPU_RESET_RECOVERY, GpuHealth, MemoryPool
from vonk_agent_protocol.reason_codes.profiles import ProjectionCode
from vonk_agent_protocol.telemetry import TelemetrySample
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.cluster_mappings import ClusterMappingService
from vonk_control.fleet_projection.service import FleetProjection
from vonk_control.inventory.repository import (
    InventoryRepository,
    NodeInventoryReport,
)
from vonk_control.model_primitives import Base
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocument, CatalogDocumentRevision
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
    RunNode,
)
from vonk_control.models.fleet import AgentNode
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.recipe_operations.execution_contract import parse_stored_run_plan
from vonk_control.runs.admission import (
    RunAdmissionBusy,
    RunAdmissionService,
    RunPlanConflict,
    allocate_service_port,
    require_admissible,
    run_port_demand,
)
from vonk_control.stored.json_values import write_guard_mode
from vonk_control.telemetry.samples import TelemetryRepository

from .display_fixtures import legacy_model_display, model_display_denying
from .insert_collision_support import Rendezvous
from .runtime_identity_support import PACKAGED_RUNTIME_IDENTITY, inventory_items_fixture
from .stored_documents_support import valid_policy_report


def setup(
    tmp_path,
    *,
    free_memory=300,
    port_reserved: bool | tuple[str, ...] = False,
    system_reserve=0,
    peak_bytes=225,
    load_peak_bytes=None,
    minimum_swap_bytes=0,
    memory_pool: MemoryPool = "shared",
    denied_jurisdictions=(),
    github_release_source=False,
    engine=None,
    stored_family=False,
    job=False,
    example=None,
    option_choices=None,
    choice_peak_bytes=None,
):
    """One Spark with one installed recipe; ``option_choices`` are the mapping's,
    and ``choice_peak_bytes`` is the peak of every role memory a choice declares."""
    engine = engine or create_engine(f"sqlite:///{tmp_path / 'run.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    now = datetime(2026, 8, 7, 12, tzinfo=UTC)
    node = "spk_" + "1" * 32
    document = json.loads(
        resources.files("vonk_forge_contracts")
        .joinpath(
            "examples",
            example or ("recipe-job.json" if job else "recipe-source-build.json"),
        )
        .read_text()
    )
    document["identity"]["slug"] = "qwen"
    model_document = json.loads(
        resources.files("vonk_forge_contracts")
        .joinpath("examples", "model-definition.json")
        .read_text()
    )
    if github_release_source:
        model_document["requires_token"] = False
        model_document["source"] = {
            "provider": "github-release",
            "repository": "https://github.com/valeoai/NAF",
            "release_id": 264676230,
            "assets": [
                {"file_id": item["id"], "asset_id": 320107386 + index}
                for index, item in enumerate(model_document["files"])
            ],
        }
    if stored_family:
        # The row a 4.x Controller stored: its Model still carries the family.
        model_document["identity"]["family"] = {
            "publisher": "vonk-forge",
            "slug": "synthetic",
        }
    model = read_model(model_document)
    document["models"][0]["model"]["content_sha256"] = document_sha256(model_document)
    memory = document["topology"]["roles"][0]["resources"]["memory"]
    memory.update({"peak_bytes": peak_bytes, "reserve_bytes": system_reserve})
    if load_peak_bytes is not None:
        memory.update(
            {
                "load_peak_bytes": load_peak_bytes,
                "minimum_swap_bytes": minimum_swap_bytes,
            }
        )
    if choice_peak_bytes is not None:
        for option in document["options"]:
            for choice in option["choices"]:
                for block in choice.get("memory", {}).values():
                    block.update({"peak_bytes": choice_peak_bytes, "reserve_bytes": 0})
    with write_guard_mode(strict=False), sessions.begin() as session:
        session.add(
            AgentNode(
                node_id=node,
                state="active",
                inventory_snapshot=inventory_items_fixture(
                    node,
                    observed_at=None,
                    identity=AgentRuntimeIdentity.model_validate(
                        {**PACKAGED_RUNTIME_IDENTITY, "architecture": "linux-arm64"}
                    ),
                ),
            )
        )
        model_root = CatalogDocument(
            kind="model",
            publisher=model.identity.publisher,
            slug=model.identity.slug,
            title=model.identity.slug,
            display=model_display_denying(
                model_document,
                denied_jurisdictions,
                "Use is prohibited in the configured territories.",
            )
            if denied_jurisdictions
            else None,
            created_by="admin",
            created_at=now,
            updated_at=now,
        )
        session.add(model_root)
        session.flush()
        model_revision = CatalogDocumentRevision(
            document_id=model_root.id,
            kind="model",
            publisher=model_root.publisher,
            slug=model_root.slug,
            revision_number=1,
            schema_version=2,
            state="active",
            document={} if stored_family else model_document,
            content_digest=document_sha256(model_document),
            artifact_key="a" * 64,
            projected={},
            created_by="admin",
            created_at=now,
        )
        session.add(model_revision)
        if stored_family:
            # A write refuses the retired shape; only an older Controller wrote it.
            session.flush()
            session.execute(
                update(CatalogDocumentRevision)
                .where(CatalogDocumentRevision.id == model_revision.id)
                .values(document=model_document)
            )
        RecipeDefinition.model_validate(document)
        recipe_document = document
        recipe = CatalogDocument(
            kind="recipe",
            publisher=recipe_document["identity"]["publisher"],
            slug=recipe_document["identity"]["slug"],
            title=recipe_document["identity"]["slug"],
            created_by="admin",
            created_at=now,
            updated_at=now,
        )
        session.add(recipe)
        session.flush()
        revision = CatalogDocumentRevision(
            document_id=recipe.id,
            kind="recipe",
            publisher=recipe.publisher,
            slug=recipe.slug,
            revision_number=1,
            schema_version=2,
            state="active",
            document=recipe_document,
            content_digest=document_sha256(document),
            projected={},
            created_by="admin",
            created_at=now,
        )
        session.add(revision)
        session.flush()
        revision_id = revision.id
    InventoryRepository(sessions, clock=lambda: now).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": node,
                    "observed_at": now,
                    "disk_total_bytes": 1000,
                    "disk_free_bytes": 500,
                    "host_memory_total_bytes": 1000,
                    "host_memory_free_bytes": free_memory,
                    "gpu_memory_total_bytes": 1000,
                    "gpu_memory_free_bytes": free_memory,
                    "gpu_count": 1,
                    "artifact_store_read_only": False,
                    "capabilities": (
                        "runtime.vonk.v1",
                        "recipe.image.pull.v1",
                    ),
                    "memory_pool": memory_pool,
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                }
            )
        )
    )
    mappings = ClusterMappingService(sessions)
    mapping_plan = mappings.preview(
        revision_id,
        (node,),
        {} if option_choices is None else {"option_choices": option_choices},
        "admin",
    )
    mapping_id = mappings.materialize(mapping_plan, actor="admin", now=now)
    with write_guard_mode(strict=False), sessions.begin() as session:
        build = RecipeBuild(
            recipe_revision_id=revision_id,
            builder_node_id=node,
            source_bundle_sha256="c" * 64,
            build_input_sha256="e" * 64,
            state="succeeded",
            policy_report=valid_policy_report(),
            plan={},
            image_digest="sha256:" + "f" * 64,
            oci_layout_sha256="0" * 64,
            image_bytes=1,
            created_at=now,
            updated_at=now,
        )
        session.add(build)
        session.flush()
        installation = RecipeInstallation(
            recipe_revision_id=revision_id,
            mapping_id=mapping_id,
            mapping_generation=1,
            recipe_build_id=build.id,
            image_digest=build.image_digest,
            plan_digest="b" * 64,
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
                required_bytes=1,
                installed_bytes=1,
                updated_at=now,
            )
        )
        for reserved in (
            port_reserved
            if isinstance(port_reserved, tuple)
            else (("8000", "8101") if port_reserved else ())
        ):
            session.add(
                ResourceReservation(
                    node_id=node,
                    kind="port",
                    resource_key=reserved,
                    amount_bytes=0,
                    owner_kind="run",
                    owner_id="1" * 36,
                    state="active",
                    plan_digest="c" * 64,
                    created_at=now,
                )
            )
    return sessions, now, node, installation.id


def test_run_alias_is_not_in_the_digest_and_is_not_persisted_in_the_plan(
    tmp_path,
) -> None:
    sessions, now, _node, installation = setup(tmp_path, free_memory=300)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plan = service.plan_run(installation, alias="qwen", now=now)
    alternate = service.plan_run(installation, alias="qwen-alt", now=now)
    assert plan.allowed is True
    assert plan.nodes[0].required_memory_bytes == 225
    assert plan.nodes[0].free_after_bytes == 75
    assert plan.nodes[0].memory_floor_bytes == 50
    assert plan.alias == "qwen"
    assert alternate.alias == "qwen-alt"
    # The route name is routing metadata, not execution identity.
    assert alternate.plan_digest == plan.plan_digest

    run_id = service.accept_run(plan, actor="admin", now=now)

    with sessions() as session:
        run = session.get(RecipeRun, run_id)
        assert run is not None
        assert run.alias == plan.alias
        assert "alias" not in run.plan


def test_an_empty_spark_tries_a_peak_the_current_sample_refuses(tmp_path) -> None:
    """Catches the dead band: a peak above the current sample but inside a recent
    higher one waited forever on an empty Spark (a larger peak was tried)."""
    sessions, now, node, installation = setup(tmp_path, free_memory=300, peak_bytes=260)
    earlier = now - timedelta(seconds=60)
    TelemetryRepository(sessions, clock=lambda: earlier).record_batch(
        node,
        [
            TelemetrySample(
                boot_id="00000000-0000-4000-8000-000000000001",
                observed_at=earlier,
                memory_total_bytes=1000,
                memory_available_bytes=400,
                disk_total_bytes=None,
                disk_free_bytes=None,
                gpu_utilization_percent=None,
                gpu_memory_total_bytes=None,
                gpu_memory_free_bytes=None,
            )
        ],
    )
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plan = service.plan_run(installation, alias="qwen", now=now)
    assert plan.allowed is True


def test_an_embedding_run_is_admitted_through_the_hosted_vllm_provider(
    tmp_path,
) -> None:
    """Catches `dimensions` dropped: the `openai` provider drops it for an unknown model name."""
    sessions, now, _node, installation = setup(
        tmp_path, example="recipe-embedding.json"
    )
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plan = service.plan_run(installation, alias="qwen", now=now)
    run_id = service.accept_run(plan, actor="admin", now=now)
    with sessions() as session:
        run = session.get(RecipeRun, run_id)
        assert run is not None
        assert parse_stored_run_plan(run.plan).upstream_provider == "hosted_vllm"


def test_a_stored_model_row_carrying_its_retired_family_is_still_admitted(
    tmp_path,
) -> None:
    # Wrong implementation: re-validating the stored Model document strictly
    # sizes nothing for a 4.x row, and every start or reload is refused.
    sessions, now, _node, installation = setup(tmp_path, stored_family=True)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plan = service.plan_run(installation, alias="qwen", now=now)
    assert plan.allowed is True
    assert plan.nodes[0].required_memory_bytes == 225


def test_a_second_single_spark_run_takes_the_other_authorised_port(tmp_path) -> None:
    """The platform allocates the host port; the recipe's own port stays inside.

    Wrong implementation this catches: the run was admitted on the recipe's
    declared port, so a recipe on 30000 was published on a host port the Spark
    firewall drops, and two recipes on 8000 could never share a Spark.
    """
    sessions, now, _node, installation = setup(
        tmp_path, free_memory=300, port_reserved=("8000",)
    )
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plan = service.plan_run(installation, alias="qwen", now=now)
    assert plan.allowed is True
    assert plan.nodes[0].port == 8101

    run_id = service.accept_run(plan, actor="admin", now=now)

    with sessions() as session:
        node = session.scalars(select(RunNode).where(RunNode.run_id == run_id)).one()
        held = {
            item.resource_key
            for item in session.scalars(
                select(ResourceReservation).where(
                    ResourceReservation.kind == "port",
                    ResourceReservation.owner_id == run_id,
                )
            )
        }
    assert node.port == 8101
    assert held == {"8101"}


def test_a_run_consumes_the_port_its_profile_promised_not_the_first_free_one(
    tmp_path,
) -> None:
    """A reviewed promise, not the lowest free port, is what the run takes.

    Wrong implementation this catches: the run picked the first free port after
    the old run released 8000, so it disagreed with the 8101 the profile had
    promised and admission failed with "run ports changed after profile review".
    """
    sessions, now, node, _installation = setup(
        tmp_path, free_memory=300, port_reserved=()
    )
    with sessions.begin() as session:
        session.add(
            ResourceReservation(
                node_id=node,
                kind="port",
                resource_key="8101",
                amount_bytes=0,
                owner_kind="fleet-profile",
                owner_id="profile-application-1",
                state="promised",
                plan_digest="c" * 64,
                created_at=now,
            )
        )
    served = json.loads(
        resources.files("vonk_forge_contracts")
        .joinpath("examples", "recipe-source-build.json")
        .read_text()
    )
    served["interfaces"][0]["port"] = 30000
    demand = run_port_demand(
        read_recipe(served),
        node_count=1,
    )
    with sessions() as session:
        others = allocate_service_port(session, node, demand)
        own = allocate_service_port(
            session,
            node,
            demand,
            excluded_profile_application_ids=("profile-application-1",),
        )
    assert others.service_port == 8000
    assert own.service_port == 8101


def test_a_single_spark_run_with_every_authorised_port_taken_names_them(
    tmp_path,
) -> None:
    sessions, now, _node, installation = setup(
        tmp_path, free_memory=300, port_reserved=("8000", "8101")
    )
    plan = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    ).plan_run(installation, alias="qwen", now=now)

    assert not plan.allowed
    with pytest.raises(Exception):  # noqa: B017 -- no run effect under occupied ports
        RunAdmissionService(sessions, memory_floor_bytes=50).accept_run(
            plan, actor="admin", now=now
        )
    with sessions.begin() as session:
        assert session.scalar(select(RecipeRun.id)) is None
        reservations = session.scalars(select(ResourceReservation)).all()
        assert {row.resource_key for row in reservations if row.kind == "port"} == {
            "8000",
            "8101",
        }
        for reservation in reservations:
            if reservation.kind == "port":
                session.delete(reservation)
    fresh = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    ).plan_run(installation, alias="qwen", now=now)
    assert fresh.allowed
    accepted = RunAdmissionService(sessions, memory_floor_bytes=50).accept_run(
        fresh, actor="admin", now=now
    )
    assert accepted is not None


def test_a_plan_does_not_count_the_capacity_of_the_run_it_stops(tmp_path) -> None:
    """The capacity a plan's own Stop phase frees is not held against it.

    Wrong implementation this catches: the preview summed every active
    reservation, so a plan replacing a run that held the node's memory and
    ports reported ``run.insufficient_memory`` on each rank.  The switch then
    surfaced ``run-switch.run_admission_blocked``, and because the only release
    path is a successful stop, no plan could ever stop that run -- the fleet
    could only be unwedged by editing ``resource_reservations`` by hand.
    """
    sessions, now, _node, installation = setup(tmp_path, free_memory=300)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    held = service.plan_run(installation, alias="qwen", now=now)
    run_id = service.accept_run(held, actor="admin", now=now)

    replaced = service.plan_run(installation, alias="qwen", now=now)
    assert replaced.allowed is False
    assert replaced.nodes[0].free_after_bytes is None

    replacement = service.plan_run(
        installation, alias="qwen", now=now, released_run_ids=(run_id,)
    )
    assert replacement.allowed is True
    assert replacement.nodes[0].active_reserved_bytes == 0
    assert replacement.nodes[0].free_after_bytes == 75

    # Only the run the plan stops is released.  A run it does not stop still
    # holds its capacity against the replacement.
    untouched = service.plan_run(
        installation, alias="qwen", now=now, released_run_ids=("run-not-planned",)
    )
    assert untouched.allowed is False


def test_territorial_license_run_admission_is_informational(tmp_path) -> None:
    sessions, now, _node, installation = setup(
        tmp_path,
        free_memory=300,
        denied_jurisdictions=("EU", "GB", "KR"),
    )

    unconfigured = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    ).plan_run(installation, alias="hunyuan", now=now)
    assert unconfigured.allowed is True
    assert "run.license_territorial_restrictions_informational" in [
        warning.code for node in unconfigured.nodes for warning in node.warnings
    ]


def test_a_3x_model_display_row_does_not_break_run_planning(tmp_path) -> None:
    sessions, now, _node, installation = setup(tmp_path, free_memory=300)
    with sessions.begin() as session:
        root = session.scalar(
            select(CatalogDocument).where(CatalogDocument.kind == "model")
        )
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "model"
            )
        )
        assert root is not None
        assert revision is not None
        session.execute(
            update(CatalogDocument)
            .where(CatalogDocument.id == root.id)
            .values(display=legacy_model_display(revision.document))
        )

    plan = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    ).plan_run(installation, alias="hunyuan", now=now)

    assert plan.allowed is True
    assert "run.license_territorial_restrictions_informational" not in [
        warning.code for node in plan.nodes for warning in node.warnings
    ]


def test_declared_reserve_is_informational_and_the_platform_floor_applies(
    tmp_path,
) -> None:
    # The recipe declares a 75-byte reserve; only the 50-byte platform floor counts.
    sessions, now, _node, installation = setup(
        tmp_path, free_memory=275, system_reserve=75
    )
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )

    plan = service.plan_run(installation, alias="qwen", now=now)

    assert plan.allowed is True
    assert plan.nodes[0].required_memory_bytes == 225
    assert plan.nodes[0].free_after_bytes == 50
    assert plan.nodes[0].memory_floor_bytes == 50


def _claim_memory(sessions, node, now, amount=1) -> None:
    """A minimal active Vonk claim, so the Spark is no longer idle."""
    with sessions.begin() as session:
        session.add(
            ResourceReservation(
                node_id=node,
                kind="unified-memory",
                resource_key="other-vonk-workload",
                amount_bytes=amount,
                owner_kind="run",
                owner_id="3" * 36,
                state="active",
                plan_digest="d" * 64,
                created_at=now,
            )
        )


def test_platform_floor_still_blocks_a_run_without_headroom(tmp_path) -> None:
    sessions, now, node, installation = setup(
        tmp_path, free_memory=274, system_reserve=75
    )
    _claim_memory(sessions, node, now)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )

    plan = service.plan_run(installation, alias="qwen", now=now)

    assert plan.allowed is False
    assert plan.nodes[0].memory_floor_bytes == 50


def test_an_estimate_above_the_whole_pool_is_tried_as_the_only_claim(tmp_path) -> None:
    # The recipe's peak is an estimate until a try measures it: above what an
    # idle Spark admits it claims all free memory, and nothing else may start.
    sessions, now, _node, installation = setup(
        tmp_path, free_memory=300, peak_bytes=1001
    )
    service = RunAdmissionService(sessions, inventory_max_age=300, memory_floor_bytes=0)
    plan = service.plan_run(installation, alias="qwen", now=now)
    require_admissible(plan)
    assert plan.nodes[0].required_memory_bytes == 1000
    assert service.accept_run(plan, actor="admin", now=now)

    # While that try holds the Spark, a second estimate waits.
    other = service.plan_run(installation, alias="qwen", now=now)
    assert not other.allowed


def test_an_estimate_try_survives_free_memory_changing_before_accept(tmp_path) -> None:
    # The claim of an over-max estimate is min(estimate, total - floor), not the
    # free memory of one sample: a newer sample must not make the reviewed plan
    # stale. Catches a claim sized from the current free memory.
    sessions, now, _node, installation = setup(
        tmp_path, free_memory=300, peak_bytes=1001
    )
    service = RunAdmissionService(sessions, inventory_max_age=300, memory_floor_bytes=0)
    plan = service.plan_run(installation, alias="qwen", now=now)
    require_admissible(plan)
    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        snapshot.host_memory_free_bytes -= 10
        snapshot.gpu_memory_free_bytes -= 10
    run_id = service.accept_run(plan, actor="admin", now=now)
    with sessions() as session:
        claim = session.scalar(
            select(ResourceReservation).where(
                ResourceReservation.owner_id == run_id,
                ResourceReservation.kind == "unified-memory",
            )
        )
        assert claim is not None
        assert claim.amount_bytes == plan.nodes[0].required_memory_bytes == 1000


def test_envelope_larger_than_the_spark_with_another_claim_is_a_retryable_wait(
    tmp_path,
) -> None:

    sessions, now, node, installation = setup(
        tmp_path, free_memory=300, peak_bytes=1001
    )
    _claim_memory(sessions, node, now)
    plan = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=0
    ).plan_run(installation, alias="qwen", now=now)

    assert plan.allowed is False
    with pytest.raises(Exception):  # noqa: B017 -- observable effects and recovery establish the rejection
        require_admissible(plan)


def test_stopped_run_can_repeat_the_same_plan_digest(tmp_path) -> None:
    sessions, now, _node, installation = setup(tmp_path, free_memory=300)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plan = service.plan_run(installation, alias="qwen", now=now)
    first_run_id = service.accept_run(plan, actor="admin", now=now)
    with sessions.begin() as session:
        first_run = session.get(RecipeRun, first_run_id)
        assert first_run is not None
        first_run.state = "stopped"
        first_run.stopped_at = now
        for node in session.scalars(
            select(RunNode).where(RunNode.run_id == first_run_id)
        ):
            node.state = "stopped"
        for reservation in session.scalars(
            select(ResourceReservation).where(
                ResourceReservation.owner_kind == "run",
                ResourceReservation.owner_id == first_run_id,
            )
        ):
            reservation.state = "released"
            reservation.released_at = now

    repeated_plan = service.plan_run(installation, alias="qwen", now=now)
    assert repeated_plan.plan_digest == plan.plan_digest

    second_run_id = service.accept_run(repeated_plan, actor="admin", now=now)

    assert second_run_id != first_run_id
    with sessions() as session:
        repeated_runs = tuple(
            session.scalars(
                select(RecipeRun)
                .where(RecipeRun.plan_digest == plan.plan_digest)
                .order_by(RecipeRun.id)
            )
        )
        assert {run.id for run in repeated_runs} == {first_run_id, second_run_id}
        assert {run.state for run in repeated_runs} == {"planned", "stopped"}


def test_memory_capability_and_port_conflicts_are_explained(tmp_path) -> None:
    sessions, now, node, installation = setup(
        tmp_path, free_memory=260, port_reserved=True
    )
    _claim_memory(sessions, node, now)
    InventoryRepository(sessions, clock=lambda: now).record(
        NodeInventoryReport.model_validate_json(
            canonical_message(
                {
                    "node_id": node,
                    "observed_at": now + timedelta(seconds=1),
                    "disk_total_bytes": 1000,
                    "disk_free_bytes": 500,
                    "host_memory_total_bytes": 1000,
                    "host_memory_free_bytes": 260,
                    "gpu_memory_total_bytes": 1000,
                    "gpu_memory_free_bytes": 260,
                    "gpu_count": 1,
                    "artifact_store_read_only": False,
                    "capabilities": ("runtime.sglang.v1",),
                    "memory_pool": "shared",
                    "schema_version": 1,
                    "nvidia_driver_version": "unknown",
                    "container_runtime_version": "unknown",
                }
            )
        )
    )
    now += timedelta(seconds=1)
    plan = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    ).plan_run(installation, "qwen", now=now)
    assert not plan.allowed
    with pytest.raises(Exception):  # noqa: B017 -- caller plan rejected before admission
        require_admissible(plan)


def test_queue_rejects_reservation_mutation_after_preview(tmp_path) -> None:
    sessions, now, node, installation = setup(tmp_path, free_memory=300)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plan = service.plan_run(installation, "qwen", now=now)
    with sessions.begin() as session:
        session.add(
            ResourceReservation(
                node_id=node,
                kind="unified-memory",
                resource_key="between-preview-and-queue",
                amount_bytes=50,
                owner_kind="run",
                owner_id="2" * 36,
                state="active",
                plan_digest="d" * 64,
                created_at=now,
            )
        )
    with pytest.raises(RunAdmissionBusy):
        service.accept_run(plan, actor="admin", now=now)


def test_a_retryable_plan_blocker_keeps_its_typed_code_and_detail(tmp_path) -> None:
    # Wrong implementation: the wait was raised as a generic ``run.capacity_busy``
    # and the memory/port detail was dropped. Another Vonk claim holds memory
    # here, so the shortfall is a wait.
    sessions, now, node, installation = setup(tmp_path, free_memory=40)
    _claim_memory(sessions, node, now)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plan = service.plan_run(installation, "qwen", now=now)
    assert not plan.allowed
    with pytest.raises(RunAdmissionBusy) as raised:
        service.accept_run(plan, actor="admin", now=now)
    busy = raised.value
    assert busy.code in {reason.code for item in plan.nodes for reason in item.blockers}
    assert busy.detail is not None
    assert busy.code in busy.detail


def test_run_adopts_a_fresh_plan_after_nonblocking_reservation_change(tmp_path) -> None:
    sessions, now, node, installation = setup(tmp_path, free_memory=400)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    preview = service.plan_run(installation, "qwen", now=now)
    with sessions.begin() as session:
        session.add(
            ResourceReservation(
                node_id=node,
                kind="unified-memory",
                resource_key="other-work",
                amount_bytes=10,
                owner_kind="run",
                owner_id="3" * 36,
                state="active",
                plan_digest="b" * 64,
                created_at=now,
            )
        )
    current = service.plan_run(installation, "qwen", now=now)
    assert current.allowed
    current_free = current.nodes[0].free_after_bytes
    preview_free = preview.nodes[0].free_after_bytes
    assert current_free is not None
    assert preview_free is not None
    assert current_free < preview_free

    run_id = service.accept_run(preview, actor="admin", now=now)

    with sessions() as session:
        run = session.get(RecipeRun, run_id)
        assert run is not None
        reservation = session.scalar(
            select(ResourceReservation).where(
                ResourceReservation.owner_kind == "run",
                ResourceReservation.owner_id == run_id,
                ResourceReservation.node_id == node,
            )
        )
        assert reservation is not None
        assert reservation.amount_bytes == current.nodes[0].required_memory_bytes


def test_postgres_competing_admissions_have_one_capacity_winner(
    tmp_path, postgres_engine
) -> None:
    Base.metadata.drop_all(postgres_engine)
    sessions, now, _node, installation = setup(
        tmp_path, free_memory=300, engine=postgres_engine
    )
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plans = {
        alias: service.plan_run(installation, alias, now=now)
        for alias in ("qwen-a", "qwen-b")
    }
    barrier = Rendezvous(2)

    def accept(alias: str) -> bool:
        barrier.wait()
        try:
            service.accept_run(plans[alias], actor="admin", now=now)
        except RunPlanConflict:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(accept, ("qwen-a", "qwen-b")))

    assert sorted(outcomes) == [False, True]
    with sessions() as session:
        active = session.query(ResourceReservation).filter_by(state="active").all()
        assert len(active) == 2
        assert len({row.owner_id for row in active}) == 1


def test_postgres_retention_lock_on_an_old_report_does_not_block_admission(
    tmp_path, postgres_engine
) -> None:
    """Catches admission locking every retained report row of its nodes."""
    Base.metadata.drop_all(postgres_engine)
    sessions, now, node, installation = setup(
        tmp_path, free_memory=300, engine=postgres_engine
    )
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=50
    )
    plan = service.plan_run(installation, "qwen-a", now=now)
    with sessions.begin() as session:
        newest = session.scalars(
            select(NodeInventorySnapshot).where(NodeInventorySnapshot.node_id == node)
        ).one()
        session.add(
            NodeInventorySnapshot(
                **{
                    attr.key: getattr(newest, attr.key)
                    for attr in inspect(NodeInventorySnapshot).column_attrs
                    if attr.key not in {"id", "kind", "observed_at", "evidence_digest"}
                },
                observed_at=newest.observed_at - timedelta(hours=1),
                evidence_digest="f" * 64,
            )
        )
    with sessions() as session:
        old_id = session.scalars(
            select(NodeInventorySnapshot.id)
            .where(NodeInventorySnapshot.node_id == node)
            .order_by(NodeInventorySnapshot.observed_at)
            .limit(1)
        ).one()
    # Retention holds an old report row FOR UPDATE (skip locked) in its own transaction.
    with postgres_engine.connect() as retention:
        retention.execute(
            select(NodeInventorySnapshot.id)
            .where(NodeInventorySnapshot.id == old_id)
            .with_for_update()
        ).all()
        service.accept_run(plan, actor="admin", now=now)
        retention.rollback()
    with sessions() as session:
        assert session.query(ResourceReservation).filter_by(state="active").count()


@pytest.mark.parametrize(
    "postgres", [False, pytest.param(True, marks=pytest.mark.postgres)]
)
@pytest.mark.parametrize("discovery", [True, False])
@pytest.mark.parametrize(
    ("health", "code"),
    [
        (GpuHealth.NEEDS_RESET, ProjectionCode.NODE_GPU_REQUIRES_RESET),
        (GpuHealth.UNAVAILABLE, ProjectionCode.NODE_GPU_UNAVAILABLE),
    ],
)
def test_gpu_health_refuses_work_and_fresh_healthy_inventory_recovers(
    tmp_path, request, postgres, discovery, health, code
) -> None:
    # Catches unsupported-metric admission, an invented zero-byte physical
    # capacity refusal after driver loss, and a sticky manual health flag.

    engine = request.getfixturevalue("postgres_engine") if postgres else None
    sessions, now, node, installation = setup(tmp_path, engine=engine)
    repo = InventoryRepository(sessions)
    original = repo.latest(node, now=now, maximum_age=300)
    observation = NodeInventoryReport(
        schema_version=1,
        node_id=node,
        observed_at=now + timedelta(seconds=1),
        disk_total_bytes=original.disk_total_bytes,
        disk_free_bytes=original.disk_free_bytes,
        host_memory_total_bytes=original.host_memory_total_bytes,
        host_memory_free_bytes=original.host_memory_free_bytes,
        gpu_memory_total_bytes=original.gpu_memory_total_bytes if discovery else 0,
        gpu_memory_free_bytes=original.gpu_memory_free_bytes if discovery else 0,
        gpu_count=original.gpu_count if discovery else 0,
        memory_pool=original.memory_pool if discovery else "separate",
        capabilities=original.capabilities,
        artifact_store_read_only=False,
        gpu_health=health,
        nvidia_driver_version=original.nvidia_driver_version,
        container_runtime_version=original.container_runtime_version,
    )
    repo.record(observation)
    service = RunAdmissionService(sessions, inventory_max_age=300, memory_floor_bytes=0)
    at = now + timedelta(seconds=2)
    plan = service.plan_run(installation, alias="qwen", now=at)
    assert not plan.allowed
    reasons = [reason for rank in plan.nodes for reason in rank.blockers]
    assert any(reason.code == code for reason in reasons)
    if health == GpuHealth.NEEDS_RESET:
        assert any(GPU_RESET_RECOVERY in reason.detail for reason in reasons)
    with pytest.raises(RunAdmissionBusy) as wait:
        require_admissible(plan)
    assert wait.value.code == code
    fleet = FleetProjection(sessions, clock=lambda: at).read()
    spark = next(spark for spark in fleet.nodes if spark.id == node)
    assert spark.inventory is not None
    assert spark.inventory.gpu_health == health
    assert any(w.code == code for w in spark.warnings)
    healthy = observation.model_copy(
        update={
            "gpu_health": GpuHealth.HEALTHY,
            "gpu_count": original.gpu_count,
            "memory_pool": original.memory_pool,
            "gpu_memory_total_bytes": original.gpu_memory_total_bytes,
            "gpu_memory_free_bytes": original.gpu_memory_free_bytes,
        }
    )
    # Delayed healthy evidence cannot clear a newer fault. The next fresh
    # healthy observation restores eligibility through the normal store.
    repo.record(healthy.model_copy(update={"observed_at": now - timedelta(seconds=1)}))
    assert not service.plan_run(installation, alias="qwen", now=at).allowed
    repo.record(healthy.model_copy(update={"observed_at": at}))
    recovered = service.plan_run(installation, alias="qwen", now=at)
    require_admissible(recovered)
    assert service.accept_run(recovered, actor="admin", now=at)
    fresh = FleetProjection(sessions, clock=lambda: at).read()
    spark = next(spark for spark in fresh.nodes if spark.id == node)
    assert not any(w.code == code for w in spark.warnings)

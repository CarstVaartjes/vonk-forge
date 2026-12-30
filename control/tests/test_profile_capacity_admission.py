"""Profile acceptance rechecks capacity under its PostgreSQL admission fence."""

from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import cast
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text

from cluster_profiles.cli_render.dispatch import render_payload
from vonk_agent_protocol.inventory import ModelStoreObject
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileInput
from vonk_control.fleet_profile_contract.switch_state import (
    FleetProfileSwitchAdapterState,
)
from vonk_control.fleet_profile_contract.vocabulary import (
    profile_switch_child_request_key,
)
from vonk_control.fleet_profiles.contracts import FleetProfileStalePlanConflict
from vonk_control.fleet_profiles.dependencies import (
    _MAX_PARKED_APPLICATION_OBSERVATIONS,
)
from vonk_control.fleet_profiles.persistence import _intended_profile
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.lifecycle.evidence import Residue
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import ResourceReservation
from vonk_control.models.fleet import (
    AgentCertificate,
    AgentNode,
    FleetProfileApplication,
    User,
)
from vonk_control.models.jobs import Job
from vonk_control.models.mapping import ClusterMapping
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.node_capacity import (
    bump_node_capacity,
    read_node_capacity_versions,
)
from vonk_control.platform_ports import ENDPOINT_HOST_PORTS, RENDEZVOUS_PORT
from vonk_control.run_switch_operations.service import RunSwitchOperationService
from vonk_control.settings import (
    PROFILE_STALL_WINDOW_SECONDS,
    STORAGE_ADMISSION_RETRY_SECONDS,
)
from vonk_control.storage_demands import (
    STORAGE_EVICTING,
    STORAGE_EVICTION_TIMED_OUT,
    STORAGE_INSUFFICIENT,
    STORAGE_WAIT_CODES,
    StorageDemands,
    StorageRelief,
)
from vonk_control.unused_storage_collection.service import UnusedStorageCollector

from . import test_profile_installed_execution as installed_execution
from .recipe_operations_support import installed_recipe, setup_services, started_recipe
from .run_switch_operations_support import (
    MODEL_ARTIFACT,
    CompleteArtifactInspector,
)
from .test_fleet_profile_api import _client, _headers
from .test_profile_installed_execution import _profile_service


def _occupying_ports(
    revision: CatalogDocumentRevision, *, rendezvous: bool
) -> tuple[str, ...]:
    """The reservations that leave a node with no port for the recipe.

    The platform allocates any free authorised endpoint host port, so occupying
    the service takes every one of them; the rendezvous port is a single key.
    """

    if rendezvous:
        return (str(RENDEZVOUS_PORT),)
    return tuple(str(port) for port in ENDPOINT_HOST_PORTS)


def _capacity_profile(tmp_path, engine, *, node_count: int = 1):
    sessions, lifecycle, _, _, _, nodes = setup_services(
        tmp_path, engine=engine, nodes=node_count
    )
    profiles, planner = _profile_service(sessions, lifecycle)
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        )
        assert revision is not None
        selector = f"{revision.publisher}/{revision.slug}"
    profile = profiles.create(
        FleetProfileInput.model_validate(
            {
                "name": "Reserve reviewed capacity",
                "assignments": [
                    {
                        "recipe_selector": selector,
                        "spark_ids": list(nodes),
                        "desired_state": "running",
                    }
                ],
            }
        ),
        actor="admin",
    )
    api, codec = _client(sessions, profiles=profiles)
    headers = _headers(codec, "administrator")
    review = api.post(f"/api/profile/{profile.number}/preview", headers=headers)
    assert review.status_code == 200, review.text
    assert review.json()["allowed"], review.text
    return sessions, profiles, planner, profile, api, headers, review.json(), nodes


@pytest.mark.parametrize("headroom", [0, -1])
def test_unified_memory_review_and_runtime_share_the_same_capacity_boundary(
    tmp_path, postgres_engine, headroom: int
) -> None:
    sessions, _, planner, profile, api, headers, _, nodes = _capacity_profile(
        tmp_path, postgres_engine
    )
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    with sessions() as session:
        mapping_id = session.scalar(select(ClusterMapping.id))
        build_id = session.scalar(select(RecipeBuild.id))
        assert mapping_id is not None
        assert build_id is not None
    installed = installed_recipe(
        lifecycle, mapping_id, build_id, nodes, request_id=str(uuid4())
    )
    original = lifecycle.preview_run(installed.owner_id, "memory-boundary")
    demand = original.nodes[0].required_memory_bytes
    floor = original.nodes[0].memory_floor_bytes
    planner._memory_floor = floor
    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        # Both views report the same available unified memory, despite their
        # different totals. Combining the smaller total with the larger used
        # amount invents occupied memory and wrongly refuses the boundary.
        snapshot.host_memory_total_bytes = demand + floor + 100
        snapshot.gpu_memory_total_bytes = demand + floor + 1_100
        snapshot.host_memory_free_bytes = demand + floor + headroom
        snapshot.gpu_memory_free_bytes = demand + floor + headroom
    runtime = lifecycle.preview_run(installed.owner_id, "memory-boundary")
    review = api.post(f"/api/profile/{profile.number}/preview", headers=headers)
    assert review.status_code == 200, review.text
    # A declared peak is an estimate: a byte short of the platform floor is
    # tried, in both views, with the same claim (the estimate, as the Spark
    # holds it less the floor). At the exact boundary it is a normal fit.
    assert review.json()["allowed"] is runtime.allowed is True
    assert runtime.nodes[0].required_memory_bytes == demand
    assert any("only claim" in item.detail for item in runtime.nodes[0].warnings) == (
        headroom != 0
    )
    fit = review.json()["assessments"][0]["assessment"]["fit_current"]["nodes"][0]
    assert fit["memory_free_after_bytes"] == runtime.nodes[0].free_after_bytes
    assert fit["memory_required_bytes"] == runtime.nodes[0].required_memory_bytes
    assert fit["memory_kind"] == runtime.nodes[0].memory_kind
    assert fit["memory_floor_bytes"] == runtime.nodes[0].memory_floor_bytes
    if headroom < 0:
        with sessions.begin() as session:
            snapshot = session.scalar(select(NodeInventorySnapshot))
            assert snapshot is not None
            snapshot.host_memory_free_bytes = demand + floor
            snapshot.gpu_memory_free_bytes = demand + floor
        runtime = lifecycle.preview_run(installed.owner_id, "memory-boundary")
        review = api.post(f"/api/profile/{profile.number}/preview", headers=headers)
        assert review.status_code == 200
        assert review.json()["allowed"]
        assert runtime.allowed
    if runtime.allowed:
        started = lifecycle.start(
            runtime,
            plan_digest=runtime.plan_digest,
            actor="admin",
            request_id=str(uuid4()),
        )
        with sessions() as session:
            claim = session.scalar(
                select(ResourceReservation).where(
                    ResourceReservation.owner_kind == "run",
                    ResourceReservation.owner_id == started.owner_id,
                    ResourceReservation.kind == "unified-memory",
                    ResourceReservation.state == "active",
                )
            )
            assert claim is not None
            assert claim.amount_bytes == demand


@pytest.mark.parametrize(
    "change",
    [
        "memory-reservation",
        "disk-reservation",
        # Not "memory-inventory": memory lost to something outside Vonk's claims
        # is a shortfall nothing here can wait out, so it is no longer parked.
        "disk-inventory",
        "service-port",
        "rendezvous-port",
    ],
)
def test_load_parks_capacity_lost_after_its_last_preview(
    tmp_path, postgres_engine, monkeypatch, change: str
) -> None:
    sessions, _, _, profile, api, headers, _review, nodes = _capacity_profile(
        tmp_path, postgres_engine, node_count=2 if change == "rendezvous-port" else 1
    )
    original_queue = FleetProfileService._queue_application
    with sessions() as session:
        original_jobs = set(session.execute(select(Job.id, Job.state)))
        original_intents = set(
            session.execute(
                select(AgentNode.node_id, AgentNode.workload_intent_ordinal)
            )
        )

    def lose_capacity(service, reviewed, **kwargs):
        with sessions.begin() as session:
            snapshot = session.scalar(select(NodeInventorySnapshot))
            assert snapshot is not None
            if change == "disk-inventory":
                snapshot.disk_free_bytes = 0
            elif change.endswith("-port"):
                revision = session.scalar(
                    select(CatalogDocumentRevision).where(
                        CatalogDocumentRevision.kind == "recipe"
                    )
                )
                assert revision is not None
                for key in _occupying_ports(
                    revision, rendezvous=change == "rendezvous-port"
                ):
                    session.add(
                        ResourceReservation(
                            node_id=nodes[0],
                            kind="port",
                            resource_key=key,
                            amount_bytes=0,
                            owner_kind="run",
                            owner_id=str(uuid4()),
                            state="active",
                            plan_digest="f" * 64,
                            created_at=service._clock(),
                        )
                    )
            else:
                kind = "disk" if change == "disk-reservation" else "unified-memory"
                session.add(
                    ResourceReservation(
                        node_id=nodes[0],
                        kind=kind,
                        resource_key="other-capacity",
                        amount_bytes=snapshot.disk_free_bytes
                        if kind == "disk"
                        else snapshot.host_memory_free_bytes,
                        owner_kind="recipe-build",
                        owner_id=str(uuid4()),
                        state="active",
                        plan_digest="f" * 64,
                        created_at=service._clock(),
                    )
                )
        return original_queue(service, reviewed, **kwargs)

    monkeypatch.setattr(FleetProfileService, "_queue_application", lose_capacity)
    response = api.post(
        f"/api/profile/{profile.number}/load",
        headers=headers,
        json={
            "request_key": str(uuid4()),
        },
    )
    # Lost capacity parks the accepted intent for automatic re-admission; it
    # issues no effect and claims no workload ordinal while it waits.
    assert response.status_code == 202, response.text
    with sessions() as session:
        (parked,) = tuple(session.scalars(select(FleetProfileApplication)))
        assert parked.state == "queued"
        assert parked.progress["admission_pending"] is True
        assert set(session.execute(select(Job.id, Job.state))) == original_jobs
        assert (
            set(
                session.execute(
                    select(AgentNode.node_id, AgentNode.workload_intent_ordinal)
                )
            )
            == original_intents
        )


def test_parked_load_names_a_failing_resource_recheck_and_proceeds_when_it_clears(
    tmp_path, postgres_engine, monkeypatch
) -> None:
    """A recheck that fails is shown with its cause, and the load resumes alone."""

    sessions, profiles, _, profile, api, headers, _review, _nodes = _capacity_profile(
        tmp_path, postgres_engine
    )
    original = RunSwitchOperationService.recheck_resources_in_session

    def defective(self, *args, **kwargs):
        raise ValueError("synthetic recheck defect")

    monkeypatch.setattr(
        RunSwitchOperationService, "recheck_resources_in_session", defective
    )
    response = api.post(
        f"/api/profile/{profile.number}/load",
        headers=headers,
        json={"request_key": str(uuid4())},
    )
    assert response.status_code == 202, response.text
    with sessions() as session:
        (parked,) = tuple(session.scalars(select(FleetProfileApplication)))
        assert parked.state == "queued"
        assert parked.current_operation_id is None
        assert parked.progress["admission_pending"] is True
        (blocker,) = cast(list[dict[str, str]], parked.progress["blockers"])
        # Not the misleading "another change is using a Spark" busy code, and
        # the cause is in the reason.
        assert "ValueError: synthetic recheck defect" in blocker["detail"]
        application_id = parked.id

    monkeypatch.setattr(
        RunSwitchOperationService, "recheck_resources_in_session", original
    )
    admitted = None
    for _ in range(6):
        profiles.tick()
        with sessions() as session:
            admitted = session.get(FleetProfileApplication, application_id)
            assert admitted is not None
            if admitted.current_operation_id is not None:
                break
    assert admitted is not None
    assert admitted.current_operation_id is not None, admitted.status_reason


@pytest.mark.parametrize("port_kind", ["service", "rendezvous"])
def test_fresh_installation_review_refuses_an_occupied_runtime_port(
    tmp_path, postgres_engine, port_kind: str
) -> None:
    sessions, profiles, _, profile, api, headers, _, nodes = _capacity_profile(
        tmp_path, postgres_engine, node_count=2 if port_kind == "rendezvous" else 1
    )
    with sessions.begin() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        )
        assert revision is not None
        for key in _occupying_ports(revision, rendezvous=port_kind == "rendezvous"):
            session.add(
                ResourceReservation(
                    node_id=nodes[0],
                    kind="port",
                    resource_key=key,
                    amount_bytes=0,
                    owner_kind="run",
                    owner_id=str(uuid4()),
                    state="active",
                    plan_digest="e" * 64,
                    created_at=profiles._clock(),
                )
            )
    response = api.post(f"/api/profile/{profile.number}/preview", headers=headers)
    assert response.status_code == 200, response.text
    assert not response.json()["allowed"]
    with sessions.begin() as session:
        for claim in session.scalars(
            select(ResourceReservation).where(
                ResourceReservation.kind == "port",
                ResourceReservation.node_id.in_(nodes),
            )
        ):
            claim.state = "released"
        session.flush()
    fresh = profiles.apply(profile.id, request_key=str(uuid4()), actor="admin")
    assert not fresh.progress.admission_pending


def test_review_reuses_only_ports_owned_by_its_exact_planned_stop(
    tmp_path, postgres_engine, capsys
) -> None:
    sessions, profiles, planner, profile, _, _, _, nodes = _capacity_profile(
        tmp_path, postgres_engine, node_count=2
    )
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    with sessions() as session:
        mapping_id = session.scalar(select(ClusterMapping.id))
        build_id = session.scalar(select(RecipeBuild.id))
        assert mapping_id is not None
        assert build_id is not None
    installation = installed_recipe(
        lifecycle, mapping_id, build_id, nodes, request_id=str(uuid4())
    )
    running = started_recipe(
        sessions,
        lifecycle,
        installation.owner_id,
        nodes,
        request_id=str(uuid4()),
        alias="prior-workload",
    )
    review = profiles.preview(profile.id)
    assert review.allowed, review.reasons
    assessment = review.assessments[0].assessment
    assert {stop.run_id for stop in assessment.stops} == {running.owner_id}
    assert not assessment.fit_current.allowed
    assert assessment.fit_after_stop is not None
    assert assessment.fit_after_stop.allowed
    assert assessment.post_stop_memory_check is None
    with sessions.begin() as session:
        reservations = tuple(
            session.scalars(
                select(ResourceReservation).where(
                    ResourceReservation.owner_kind == "run",
                    ResourceReservation.owner_id == running.owner_id,
                    ResourceReservation.kind == "port",
                    ResourceReservation.state == "active",
                )
            )
        )
        claimed = {(row.node_id, int(row.resource_key)) for row in reservations}
        reviewed = {
            (node.node_id, port)
            for node in assessment.fit_after_stop.nodes
            for port in node.ports_required
        }
        assert reviewed == claimed

    first_node = assessment.fit_current.nodes[0]
    assert first_node.memory_required_bytes is not None
    assert first_node.memory_floor_bytes is not None
    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        # Keep total capacity feasible while the existing aggregate free
        # observation is too small. Review must bind the exact run stop and
        # defer the real memory fit to fresh post-stop inventory.
        snapshot.host_memory_free_bytes = (
            first_node.memory_required_bytes + first_node.memory_floor_bytes - 1
        )
        snapshot.gpu_memory_free_bytes = snapshot.host_memory_free_bytes
    conditional = profiles.preview(profile.id)
    assert conditional.allowed, conditional.reasons
    conditional_assessment = conditional.assessments[0].assessment
    assert conditional_assessment.fit_after_stop is None
    assert conditional_assessment.post_stop_memory_check is not None
    assert conditional_assessment.post_stop_memory_check.stop_run_ids == [
        running.owner_id
    ]
    assert conditional.admission_decisions[0].post_stop_memory_check == (
        conditional_assessment.post_stop_memory_check
    )
    render_payload(conditional.model_dump(mode="json"), "profile", action="preview")
    rendered = capsys.readouterr().out
    assert "recheck fresh capacity before preparing or starting" in rendered
    assert running.owner_id in rendered

    with sessions.begin() as session:
        # A matching identifier on another kind of owner is not authority to
        # borrow its port. The stop only releases this exact run's claims.
        rendezvous = session.scalar(
            select(ResourceReservation).where(
                ResourceReservation.owner_kind == "run",
                ResourceReservation.owner_id == running.owner_id,
                ResourceReservation.resource_key == "29500",
                ResourceReservation.state == "active",
            )
        )
        assert rendezvous is not None
        rendezvous.owner_kind = "unrelated"
    changed = profiles.preview(profile.id)
    assert not changed.allowed


def test_admission_accepts_changed_headroom_without_reopening_storage_or_capabilities(
    tmp_path,
    postgres_engine,
    monkeypatch,
) -> None:
    sessions, _, planner, profile, api, headers, _review, _ = _capacity_profile(
        tmp_path, postgres_engine
    )
    original_queue = FleetProfileService._queue_application

    def unexpected(*args, **kwargs):
        raise AssertionError("Admission opened an external inspection boundary")

    def change_observation(service, reviewed, **kwargs):
        with sessions.begin() as session:
            snapshot = session.scalar(select(NodeInventorySnapshot))
            assert snapshot is not None
            snapshot.host_memory_free_bytes -= 1
            snapshot.gpu_memory_free_bytes -= 1
            snapshot.disk_free_bytes -= 1
        monkeypatch.setattr(planner._artifacts, "inspect", unexpected)
        monkeypatch.setattr(planner, "_build_archive_available", unexpected)
        return original_queue(service, reviewed, **kwargs)

    monkeypatch.setattr(FleetProfileService, "_queue_application", change_observation)
    response = api.post(
        f"/api/profile/{profile.number}/load",
        headers=headers,
        json={
            "request_key": str(uuid4()),
        },
    )
    assert response.status_code == 202, response.text


@pytest.mark.parametrize("writer", ["inventory", "reservation"])
def test_capacity_writer_is_excluded_until_profile_acceptance_commits(
    tmp_path,
    postgres_engine,
    monkeypatch,
    writer: str,
) -> None:
    sessions, profiles, _, profile, api, headers, _review, nodes = _capacity_profile(
        tmp_path, postgres_engine
    )
    reservation_id = str(uuid4())
    with sessions.begin() as session:
        session.add(
            ResourceReservation(
                id=reservation_id,
                node_id=nodes[0],
                kind="unified-memory",
                resource_key="competing-capacity",
                amount_bytes=0,
                owner_kind="recipe-build",
                owner_id=str(uuid4()),
                state="active",
                plan_digest="e" * 64,
                created_at=profiles._clock(),
            )
        )
        session.flush()
    with sessions.begin() as session:
        versions = read_node_capacity_versions(session, (nodes[0],))
        assert versions == {nodes[0]: 0}
    checked = threading.Event()
    release = threading.Event()
    adapter = profiles._switch_adapter
    assert adapter is not None
    validate = adapter.validate_resources_in_session

    def pause_after_check(session, assignments, reviewed):
        validate(session, assignments, reviewed)
        checked.set()
        assert release.wait(30), "test did not release admission"

    monkeypatch.setattr(adapter, "validate_resources_in_session", pause_after_check)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            api.post,
            f"/api/profile/{profile.number}/load",
            headers=headers,
            json={
                "request_key": str(uuid4()),
            },
        )
        try:
            assert checked.wait(30)

            def expected_failure(session):
                session.execute(text("SET LOCAL lock_timeout = '100ms'"))
                if writer == "inventory":
                    row = session.scalar(select(NodeInventorySnapshot))
                    assert row is not None
                    row.host_memory_free_bytes = row.gpu_memory_free_bytes = 0
                else:
                    reservation = session.get(ResourceReservation, reservation_id)
                    assert reservation is not None
                    reservation.amount_bytes = 1_000_000
                session.flush()

            # Under L10 Part 6 + L11, profile acceptance no longer holds
            # FOR UPDATE NOWAIT on NodeInventorySnapshot or ResourceReservation;
            # concurrent capacity writers coordinate via node_capacity CAS, so
            # bumping the node's capacity version while acceptance is paused
            # invalidates the stale acceptance instead of locking table rows.
            with sessions.begin() as session:
                expected_failure(session)
                versions = read_node_capacity_versions(session, (nodes[0],))
                bump_node_capacity(session, versions, holder="capacity-writer")
        finally:
            release.set()
        response = pending.result(timeout=30)
    assert response.status_code == 202, response.text
    with sessions() as session:
        parked = session.scalar(
            select(FleetProfileApplication).where(
                FleetProfileApplication.id == response.json()["id"]
            )
        )
        assert parked is not None
        assert parked.progress["admission_pending"] is True


def test_profile_load_parks_while_shared_node_admission_is_held(
    tmp_path, postgres_engine
) -> None:
    sessions, profiles, planner, profile, api, headers, _, nodes = _capacity_profile(
        tmp_path, postgres_engine
    )
    lifecycle = planner._lifecycle
    assert lifecycle is not None
    with sessions() as session:
        mapping_id = session.scalar(select(ClusterMapping.id))
        build_id = session.scalar(select(RecipeBuild.id))
        assert mapping_id is not None
        assert build_id is not None
    installation = installed_recipe(
        lifecycle, mapping_id, build_id, nodes, request_id=str(uuid4())
    )
    review = api.post(f"/api/profile/{profile.number}/preview", headers=headers)
    assert review.status_code == 200, review.text
    assert review.json()["allowed"], review.text
    run_plan = lifecycle.preview_run(installation.owner_id, "shared-node-admission")
    assert run_plan.allowed, run_plan.nodes
    request_key = str(uuid4())
    with sessions() as session:
        intents_before = set(
            session.execute(
                select(AgentNode.node_id, AgentNode.workload_intent_ordinal)
            )
        )

    run_thread_ids: list[int] = []
    run_key_acquired = threading.Event()
    release_run = threading.Event()
    observed_keys: list[tuple[int, str]] = []

    def record_capacity_attempt(
        _connection, _cursor, statement, parameters, _context, _many
    ):
        if (
            "UPDATE node_capacity" not in statement
            and "INSERT INTO node_capacity" not in statement
            and "UPDATE agent_nodes" not in statement
        ):
            return
        values = parameters if isinstance(parameters, dict) else {}
        if nodes[0] in values.values():
            observed_keys.append((threading.get_ident(), nodes[0]))

    def hold_after_run_admission_key(
        _connection, _cursor, statement, parameters, _context, _many
    ):
        if "UPDATE node_capacity" not in statement:
            return
        values = parameters if isinstance(parameters, dict) else {}
        thread_id = threading.get_ident()
        if (
            nodes[0] in values.values()
            and run_thread_ids
            and thread_id == run_thread_ids[0]
        ):
            run_key_acquired.set()
            assert release_run.wait(timeout=10), (
                "test did not release the run admission"
            )

    def start_run():
        run_thread_ids.append(threading.get_ident())
        return lifecycle.start(
            run_plan,
            plan_digest=run_plan.plan_digest,
            actor="admin",
            request_id=str(uuid4()),
        )

    event.listen(postgres_engine, "before_cursor_execute", record_capacity_attempt)
    event.listen(postgres_engine, "after_cursor_execute", hold_after_run_admission_key)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(start_run)
            try:
                assert run_key_acquired.wait(timeout=10)
                response = api.post(
                    f"/api/profile/{profile.number}/load",
                    headers=headers,
                    json={
                        "request_key": request_key,
                    },
                )
                assert sum(key == nodes[0] for _, key in observed_keys) >= 2
                assert any(
                    thread_id != run_thread_ids[0] and key == nodes[0]
                    for thread_id, key in observed_keys
                )
                assert response.status_code == 202, response.text
                with sessions() as session:
                    parked = session.scalar(
                        select(FleetProfileApplication).where(
                            FleetProfileApplication.request_key == request_key
                        )
                    )
                    assert parked is not None
                    assert parked.state == "queued"
                    assert parked.progress["admission_pending"] is True
                    assert (
                        set(
                            session.execute(
                                select(
                                    AgentNode.node_id, AgentNode.workload_intent_ordinal
                                )
                            )
                        )
                        == intents_before
                    )
            finally:
                release_run.set()
            started = future.result(timeout=10)
    finally:
        release_run.set()
        event.remove(postgres_engine, "before_cursor_execute", record_capacity_attempt)
        event.remove(
            postgres_engine, "after_cursor_execute", hold_after_run_admission_key
        )

    assert started.id
    # A parked, already-fenced retry must not wait for unrelated job writers.
    # The original whole-table admission fence treated routine worker DML as a
    # fleet-wide blocker even though this retry only needs its reviewed rows.
    unrelated_writer = sessions()
    try:
        unrelated_writer.execute(text("LOCK TABLE jobs IN ROW EXCLUSIVE MODE"))
        assert profiles.tick()
    finally:
        unrelated_writer.rollback()
        unrelated_writer.close()
    with sessions() as session:
        assert session.scalar(select(Job.id).where(Job.id == started.id)) is not None
        application = session.scalar(
            select(FleetProfileApplication).where(
                FleetProfileApplication.request_key == request_key
            )
        )
        assert application is not None


def test_pending_admission_constraint_defect_fails_at_once_and_a_fresh_load_is_admitted(
    tmp_path,
    postgres_engine,
) -> None:
    """A schema refusal is a defect: the load fails naming the constraint (never
    retried as it stands), and once it is corrected a fresh load is admitted."""

    sessions, profiles, _, profile, _, _, _, _ = _capacity_profile(
        tmp_path, postgres_engine
    )
    review = profiles.preview(profile.id)
    pending = profiles._create_pending_application(
        review,
        request_key=str(uuid4()),
        actor="admin",
        operation_kind="fleet-profile.apply",
    )
    profiles._defer_pending_application(
        pending.id, "initial contention", retry_delay=timedelta(0)
    )
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE resource_reservations DROP CONSTRAINT ck_reservations_state"
            )
        )
        connection.execute(
            text(
                "ALTER TABLE resource_reservations ADD CONSTRAINT ck_reservations_state CHECK (state IN ('active','released','expired') AND amount_bytes>=0)"
            )
        )
    assert profiles.tick()
    with sessions() as session:
        row = session.get(FleetProfileApplication, pending.id)
        assert row is not None
        assert row.state == "failed"
        assert "ck_reservations_state" in (row.status_reason or "")
        assert row.progress["admission_pending"] is False
        assert row.current_operation_id is None
    assert not profiles._observe_pending_admissions(profiles._clock())
    with postgres_engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE resource_reservations DROP CONSTRAINT ck_reservations_state"
            )
        )
        connection.execute(
            text(
                "ALTER TABLE resource_reservations ADD CONSTRAINT ck_reservations_state CHECK (state IN ('active','promised','released','expired') AND amount_bytes>=0)"
            )
        )
    fresh = profiles.apply(profile.id, request_key=str(uuid4()), actor="admin")
    with sessions() as session:
        row = session.get(FleetProfileApplication, fresh.id)
        assert row is not None
        assert row.progress["admission_pending"] is False
        assert row.state == "queued"


def test_due_pending_admission_is_not_hidden_by_newer_delayed_rows(
    tmp_path, postgres_engine
) -> None:
    """Only due rows consume the bounded newest-intent observation batch."""
    sessions, profiles, _, profile, _, _, _, _ = _capacity_profile(
        tmp_path, postgres_engine
    )
    review = profiles.preview(profile.id)
    due = profiles._create_pending_application(
        review,
        request_key=str(uuid4()),
        actor="admin",
        operation_kind="fleet-profile.apply",
    )
    profiles._defer_pending_application(
        due.id, "initial contention", retry_delay=timedelta(0)
    )

    delayed_profile = profiles.create(
        FleetProfileInput.model_validate({"name": "Delayed no-op", "assignments": []}),
        actor="admin",
    )
    delayed_review = profiles.preview(delayed_profile.id)
    assert delayed_review.allowed
    assert not delayed_review.steps

    original_clock = profiles._clock()
    delayed_rows = []
    for index in range(_MAX_PARKED_APPLICATION_OBSERVATIONS):
        later = original_clock + timedelta(seconds=index + 1)
        profiles._clock = lambda later=later: later
        delayed = profiles._create_pending_application(
            delayed_review,
            request_key=str(uuid4()),
            actor="admin",
            operation_kind="fleet-profile.apply",
        )
        profiles._defer_pending_application(
            delayed.id, "later request is not due", retry_delay=timedelta(hours=1)
        )
        delayed_rows.append(delayed.id)

    worker_now = original_clock + timedelta(seconds=len(delayed_rows))
    profiles._clock = lambda: worker_now
    assert profiles._observe_pending_admissions(worker_now)

    with sessions() as session:
        recovered = session.get(FleetProfileApplication, due.id)
        assert recovered is not None
        assert recovered.request_key == due.request_key
        assert recovered.state == "queued", recovered.status_reason
        assert recovered.progress["admission_pending"] is False
        assert recovered.current_operation_id is None
        for delayed_id in delayed_rows:
            delayed = session.get(FleetProfileApplication, delayed_id)
            assert delayed is not None
            assert delayed.progress["admission_pending"] is True


def test_a_waiting_newer_load_does_not_supersede_an_older_due_load(
    tmp_path, postgres_engine
) -> None:
    """A newer load still waiting owns no Sparks, so the due older load proceeds.

    The newer load has no step on the Spark, but its accepted scope covers it.
    """
    sessions, profiles, _, profile, _, _, _, nodes = _capacity_profile(
        tmp_path, postgres_engine
    )
    older = profiles._create_pending_application(
        profiles.preview(profile.id),
        request_key=str(uuid4()),
        actor="admin",
        operation_kind="fleet-profile.apply",
    )
    profiles._defer_pending_application(
        older.id, "initial contention", retry_delay=timedelta(0)
    )
    stepless = profiles.create(
        FleetProfileInput.model_validate({"name": "Stepless", "assignments": []}),
        actor="admin",
    )
    stepless_review = profiles.preview(stepless.id)
    assert not stepless_review.steps
    assert set(nodes) <= set(stepless_review.scope.node_ids)
    original_clock = profiles._clock()
    profiles._clock = lambda: original_clock + timedelta(seconds=1)
    newer = profiles._create_pending_application(
        stepless_review,
        request_key=str(uuid4()),
        actor="admin",
        operation_kind="fleet-profile.apply",
    )
    profiles._defer_pending_application(
        newer.id, "later request is not due", retry_delay=timedelta(hours=1)
    )

    worker_now = original_clock + timedelta(seconds=1)
    profiles._clock = lambda: worker_now
    assert profiles._observe_pending_admissions(worker_now)
    with sessions() as session:
        admitted = session.get(FleetProfileApplication, older.id)
        parked = session.get(FleetProfileApplication, newer.id)
        assert admitted is not None
        assert parked is not None
        assert admitted.state == "queued", admitted.status_reason
        assert admitted.progress["admission_pending"] is False
        assert parked.state == "queued", parked.status_reason
        assert parked.progress["admission_pending"] is True


def test_a_stale_plan_refusal_a_fresh_review_cannot_change_ends_the_load(
    tmp_path, postgres_engine, monkeypatch
) -> None:
    """Admission refuses the plan as stale, but the fresh review sees exactly
    what was reviewed: planning again changes nothing, so the load ends failed
    with the typed refusal instead of re-planning for ever."""
    sessions, profiles, _, profile, _, _, _, _ = _capacity_profile(
        tmp_path, postgres_engine
    )
    pending = profiles._create_pending_application(
        profiles.preview(profile.id),
        request_key=str(uuid4()),
        actor="admin",
        operation_kind="fleet-profile.apply",
    )
    profiles._defer_pending_application(
        pending.id, "initial contention", retry_delay=timedelta(0)
    )

    def refuse(*_args, **_kwargs):
        raise FleetProfileStalePlanConflict("reviewed effects differ")

    monkeypatch.setattr(profiles, "_queue_application", refuse)
    # The first refusal marks the plan stale; the next observation reviews it
    # afresh once, and the identical refusal of that review ends the load.
    for _ in range(2):
        assert profiles._observe_pending_admissions(profiles._clock())

    with sessions() as session:
        row = session.get(FleetProfileApplication, pending.id)
        assert row is not None
        assert row.state == LifecycleState.FAILED.value
        progress = FleetProfileApplicationProgress.model_validate(row.progress)
        assert not progress.admission_pending
        codes = [item.code for item in progress.blockers]
        assert codes == [FleetProfileStalePlanConflict.code]


def test_profile_admission_recovers_after_agent_heartbeat_row_lock(
    tmp_path, postgres_engine
) -> None:
    """A live node contact parks admission, then restart dispatches same intent."""
    sessions, profiles, planner, profile, api, headers, review, nodes = (
        _capacity_profile(tmp_path, postgres_engine)
    )
    request_key = str(uuid4())
    with sessions() as session:
        before_ordinal = session.scalar(
            select(AgentNode.workload_intent_ordinal).where(
                AgentNode.node_id == nodes[0]
            )
        )
        before_jobs = tuple(
            row.id for row in session.scalars(select(Job).order_by(Job.id))
        )
        certificate = session.scalar(
            select(AgentCertificate).where(AgentCertificate.node_id == nodes[0])
        )
        assert before_ordinal is not None
        assert certificate is not None
        certificate_serial = certificate.serial

    heartbeat = sessions()
    try:
        node = heartbeat.get(
            AgentNode, nodes[0], with_for_update=True, populate_existing=True
        )
        certificate = heartbeat.get(AgentCertificate, certificate_serial)
        assert node is not None
        assert certificate is not None
        AgentJobService._record_contact(
            heartbeat,
            node,
            certificate,
            profiles._clock() + timedelta(seconds=1),
            None,
            None,
            None,
        )
        heartbeat.flush()

        response = api.post(
            f"/api/profile/{profile.number}/load",
            headers=headers,
            json={"request_key": request_key},
        )
        assert response.status_code == 202, response.text

        with sessions() as session:
            pending = session.scalar(
                select(FleetProfileApplication).where(
                    FleetProfileApplication.request_key == request_key
                )
            )
            assert pending is not None
            pending_id = pending.id
            pending_plan_digest = pending.plan_digest
            assert pending.state == "queued"
            assert pending.progress["admission_pending"] is True
            assert pending.current_operation_id is None
            assert (
                session.scalar(
                    select(AgentNode.workload_intent_ordinal).where(
                        AgentNode.node_id == nodes[0]
                    )
                )
                == before_ordinal
            )
            assert (
                tuple(row.id for row in session.scalars(select(Job).order_by(Job.id)))
                == before_jobs
            )
            due_at = pending.next_action_at
            assert isinstance(due_at, datetime)
            due = due_at.replace(tzinfo=UTC)

        profiles._clock = lambda: due
        assert profiles.tick()
        with sessions() as session:
            deferred = session.get(FleetProfileApplication, pending_id)
            assert deferred is not None
            assert deferred.progress["admission_pending"] is True
            assert deferred.current_operation_id is None
            assert deferred.status_reason is not None
            next_retry_raw = deferred.next_action_at
            assert isinstance(next_retry_raw, datetime)
            next_retry = next_retry_raw.replace(tzinfo=UTC)
            assert next_retry > due
            assert (
                tuple(row.id for row in session.scalars(select(Job).order_by(Job.id)))
                == before_jobs
            )
    finally:
        heartbeat.commit()
        heartbeat.close()

    assert planner._lifecycle is not None
    restarted, _ = _profile_service(sessions, planner._lifecycle)
    restarted._clock = lambda: next_retry + timedelta(seconds=1)
    assert restarted.tick()

    with sessions() as session:
        recovered = session.get(FleetProfileApplication, pending_id)
        assert recovered is not None
        assert recovered.request_key == request_key
        assert recovered.plan_digest == pending_plan_digest
        assert recovered.progress["admission_pending"] is False
        intended = _intended_profile(recovered, session=session)
        assert not isinstance(intended, Residue)
        assert intended.reviewed_plan_digest == review["plan_digest"]
        switch_state = FleetProfileSwitchAdapterState.model_validate_json(
            canonical_message(recovered.progress["switch_adapter"])
        )
        assert switch_state.pending_children
        for pending_child in switch_state.pending_children:
            item = switch_state.queue[pending_child.queue_index]
            assert pending_child.kind == item.kind
            expected_child_request = profile_switch_child_request_key(
                recovered.id, pending_child.queue_index, item.kind, item.id
            )
            child = session.scalar(
                select(Job).where(Job.request_id == expected_child_request)
            )
            assert child is not None
            assert child.id == pending_child.operation_id


def test_queued_admission_survives_submitter_death_before_first_attempt(
    tmp_path, postgres_engine
) -> None:
    """A committed pending intent must survive death before defer or admission."""
    sessions, profiles, planner, profile, _, _, _, _ = _capacity_profile(
        tmp_path, postgres_engine
    )
    review = profiles.preview(profile.id)
    pending = profiles._create_pending_application(
        review,
        request_key=str(uuid4()),
        actor="admin",
        operation_kind="fleet-profile.apply",
    )
    retry = pending.next_attempt_at
    assert retry is not None
    # Reconstruct the service with no submitter memory, as after worker restart.
    assert planner._lifecycle is not None
    restarted, _ = _profile_service(sessions, planner._lifecycle)
    restarted._clock = lambda: retry
    assert restarted.tick()
    with sessions() as session:
        row = session.get(FleetProfileApplication, pending.id)
        assert row is not None
        assert row.progress["admission_pending"] is False
        assert row.plan_digest == pending.plan_digest
        restarted_intent = _intended_profile(row, session=session)
        assert not isinstance(restarted_intent, Residue)
        assert restarted_intent.reviewed_plan_digest == review.plan_digest
        assert row.state == "running", row.status_reason
        assert row.current_operation_id is not None


@pytest.mark.parametrize("authority_change", ["disabled", "demoted", "removed"])
def test_pending_admission_continues_under_platform_authority_after_actor_revocation(
    tmp_path, postgres_engine, authority_change: str
) -> None:
    """Accepted recovery fences work; revocation only denies new user changes."""
    sessions, profiles, planner, profile, api, headers, _, nodes = _capacity_profile(
        tmp_path, postgres_engine
    )
    review = profiles.preview(profile.id)
    pending = profiles._create_pending_application(
        review,
        request_key=str(uuid4()),
        actor="admin",
        operation_kind="fleet-profile.apply",
    )
    retry_at = pending.next_attempt_at
    assert retry_at is not None

    with sessions() as session:
        before_ordinal = session.scalar(
            select(AgentNode.workload_intent_ordinal).where(
                AgentNode.node_id == nodes[0]
            )
        )
        before_jobs = set(session.scalars(select(Job.id)))
        assert before_ordinal is not None
    with sessions.begin() as session:
        author = session.scalar(
            select(User).where(User.subject == "admin").with_for_update()
        )
        assert author is not None
        if authority_change == "removed":
            session.delete(author)
        elif authority_change == "disabled":
            author.disabled_at = retry_at
        else:
            author.role = "viewer"

    # Reconstruct the worker so admission cannot depend on cached user authority.
    assert planner._lifecycle is not None
    restarted, _ = _profile_service(sessions, planner._lifecycle)
    restarted._clock = lambda: retry_at
    assert restarted.tick()

    with sessions() as session:
        row = session.get(FleetProfileApplication, pending.id)
        assert row is not None
        assert row.request_key == pending.request_key
        assert row.plan_digest == pending.plan_digest
        assert row.state == "running", row.status_reason
        assert row.progress["admission_pending"] is False
        ordinal = row.progress["workload_intent_ordinal"]
        assert ordinal == before_ordinal + 1
        assert dict(
            session.execute(
                select(AgentNode.node_id, AgentNode.workload_intent_ordinal).where(
                    AgentNode.node_id.in_(nodes)
                )
            ).all()
        ) == dict.fromkeys(nodes, ordinal)
        assert row.current_operation_id is not None
        switch_state = FleetProfileSwitchAdapterState.model_validate_json(
            canonical_message(row.progress["switch_adapter"])
        )
        assert switch_state.pending_children
        for pending_child in switch_state.pending_children:
            item = switch_state.queue[pending_child.queue_index]
            expected_request = profile_switch_child_request_key(
                row.id, pending_child.queue_index, item.kind, item.id
            )
            child = session.get(Job, pending_child.operation_id)
            assert child is not None
            assert child.id not in before_jobs
            assert child.request_id == expected_request
            assert child.payload["workload_intent_ordinal"] == ordinal
            assert set(child.targets) == set(nodes)
        admitted_jobs = set(session.scalars(select(Job.id)))

    # Platform maintenance does not grant the revoked non-admin new authority.
    denied_request_key = str(uuid4())
    with pytest.raises(Exception) as _ending:
        restarted.apply(profile.id, request_key=denied_request_key, actor="admin")
    with sessions() as session:
        assert (
            session.scalar(
                select(FleetProfileApplication).where(
                    FleetProfileApplication.request_key == denied_request_key
                )
            )
            is None
        )
        assert set(session.scalars(select(Job.id))) == admitted_jobs
        node = session.get(AgentNode, nodes[0])
        assert node is not None
        assert node.workload_intent_ordinal == ordinal
        row = session.get(FleetProfileApplication, pending.id)
        assert row is not None
        assert row.state == "running"

    # The denial leaves no gate against a fresh change by a current administrator.
    changed = api.put(
        f"/api/profile/{profile.number}",
        headers=headers,
        json={
            "name": "Fresh authorized change",
            "assignments": [],
            "expected_revision": profile.revision,
        },
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["revision"] == profile.revision + 1


def test_late_submitter_cleanup_preserves_superseded_receipt(
    tmp_path, postgres_engine, monkeypatch
) -> None:
    """A stale submitter cannot delete a receipt cancelled during admission."""
    sessions, profiles, _, profile, _, _, _, _ = _capacity_profile(
        tmp_path, postgres_engine
    )
    request_key = str(uuid4())

    def cancel_before_refusal(_preview, *, pending_application_id, **_kwargs):
        with sessions.begin() as session:
            row = session.get(
                FleetProfileApplication,
                pending_application_id,
                with_for_update=True,
            )
            assert row is not None
            row.state = "cancelled"
            row.status_reason = "newer profile intent superseded this request"
        raise FleetProfileStalePlanConflict("pending intent was superseded")

    monkeypatch.setattr(profiles, "_queue_application", cancel_before_refusal)

    result = profiles.apply(
        profile.id,
        request_key=request_key,
        actor="admin",
    )

    assert result.state == "cancelled"
    assert result.status_reason == "newer profile intent superseded this request"
    with sessions() as session:
        row = session.scalar(
            select(FleetProfileApplication).where(
                FleetProfileApplication.request_key == request_key
            )
        )
        assert row is not None
        assert row.state == "cancelled"
        assert row.request_key == request_key


@pytest.mark.parametrize("winner", ["admitted", "cancelled"])
@pytest.mark.parametrize("late_outcome", ["defer", "finish", "discard"])
def test_late_admission_outcome_preserves_concurrent_winner(
    tmp_path, postgres_engine, winner, late_outcome
) -> None:
    """A losing observer cannot resurrect cancelled work or undo admission."""
    sessions, profiles, _, profile, _, _, _, _ = _capacity_profile(
        tmp_path, postgres_engine
    )
    review = profiles.preview(profile.id)
    pending = profiles._create_pending_application(
        review,
        request_key=str(uuid4()),
        actor="admin",
        operation_kind="fleet-profile.apply",
    )
    attempted = threading.Event()

    def observe_read(connection, cursor, statement, parameters, context, executemany):
        if "SELECT fleet_profile_applications" in statement:
            attempted.set()

    def report_late_outcome():
        if late_outcome == "defer":
            profiles._defer_pending_application(
                pending.id, "obsolete observer contention"
            )
        elif late_outcome == "discard":
            profiles._discard_pending_application(pending.id)
        else:
            profiles._finish_pending_admission(
                pending.id,
                state=LifecycleState.FAILED,
                reason="obsolete observer failure",
            )

    owner = sessions()
    try:
        row = owner.get(FleetProfileApplication, pending.id, with_for_update=True)
        assert row is not None
        row.state = "queued" if winner == "admitted" else "cancelled"
        row.progress = {**row.progress, "admission_pending": winner != "admitted"}
        row.status_reason = "concurrent owner won"
        owner.flush()
        event.listen(postgres_engine, "before_cursor_execute", observe_read)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(report_late_outcome)
            try:
                assert attempted.wait(timeout=30)
            finally:
                owner.commit()
            future.result(timeout=30)
    finally:
        owner.rollback()
        owner.close()
        event.remove(postgres_engine, "before_cursor_execute", observe_read)
    with sessions() as session:
        current = session.get(FleetProfileApplication, pending.id)
        assert current is not None
        assert current.state == ("queued" if winner == "admitted" else "cancelled")
        assert current.progress["admission_pending"] == (winner != "admitted")
        assert current.status_reason == "concurrent owner won"


# -- disk the load waits for ----------------------------------------------------


class _Relief:
    """A storage reclaimer's answer, recording what the waiting load asked for."""

    def __init__(self, code: str, *, paused: bool = False) -> None:
        self.code = code
        self.paused = paused
        self.asked: list[tuple[str, int, str]] = []
        self.inventory_observed_at: datetime | None = None

    def __call__(self, node_id, missing_bytes, *, source, subject, reason):

        self.asked.append((node_id, missing_bytes, source))
        return StorageRelief(
            self.code,
            missing_bytes,
            0,
            f"Needs {missing_bytes} more free bytes; the loaded profile "
            "holds the rest.",
            paused=self.paused,
            inventory_observed_at=self.inventory_observed_at,
        )


def _load_short_of_disk(
    tmp_path,
    monkeypatch,
    relief: _Relief | None,
    engine=None,
    *,
    store: Callable[[NodeInventorySnapshot], None] | None = None,
):
    """A load whose Spark loses its free disk after the review accepted it;
    ``store`` then also changes what that Spark reports of its model store."""

    sessions, profiles, planner, profile, api, headers, _review, nodes = (
        _capacity_profile(tmp_path, engine)
    )
    if relief is None:
        lifecycle = planner._lifecycle
        assert lifecycle is not None
        planner._clock = lambda: profiles._clock()  # noqa: PLW0108 -- reads the replaceable clock or attribute late
        lifecycle._clock = lambda: profiles._clock()  # noqa: PLW0108 -- reads the replaceable clock or attribute late
        collector = UnusedStorageCollector(
            sessions,
            clock=lambda: profiles._clock(),  # noqa: PLW0108 -- reads the replaceable clock or attribute late
            lifecycle=lifecycle,
        )
        profiles.bind_storage_relief(collector.relief_for_spark)
    else:
        profiles.bind_storage_relief(relief)
    original_queue = FleetProfileService._queue_application

    def lose_disk(service, reviewed, **kwargs):
        with sessions.begin() as session:
            snapshot = session.scalar(select(NodeInventorySnapshot))
            assert snapshot is not None
            snapshot.disk_free_bytes = 0
            if store is not None:
                store(snapshot)
        return original_queue(service, reviewed, **kwargs)

    monkeypatch.setattr(FleetProfileService, "_queue_application", lose_disk)
    response = api.post(
        f"/api/profile/{profile.number}/load",
        headers=headers,
        json={"request_key": str(uuid4())},
    )
    assert response.status_code == 202, response.text
    monkeypatch.setattr(FleetProfileService, "_queue_application", original_queue)
    return sessions, profiles, nodes, planner._lifecycle


#: Another unused object on the Spark, besides the load's own file.
_OTHER_OBJECT = "5a" * 32


@pytest.mark.parametrize("own_file_unused", [False, True])
def test_admission_deducts_only_own_files_the_unused_bytes_count(
    tmp_path, monkeypatch, own_file_unused: bool
) -> None:
    """Catches a phantom disk wait: the agent leaves a load's own files out of
    its unused bytes while live work protects them, yet admission deducted
    them again, so the load waited for bytes the collector never found
    missing (live: 510 GB reused, 493 GB unused). Own files the unused bytes
    do count are still deducted: no overcommit."""

    monkeypatch.setattr(
        installed_execution,
        "CompleteArtifactInspector",
        partial(CompleteArtifactInspector, held_on_sparks=True),
    )
    # Besides the load's own 1,024-byte file the store holds another unused
    # object: room for the load's few dozen bytes, or only 10 bytes.
    other = 10 if own_file_unused else 500

    def store(snapshot: NodeInventorySnapshot) -> None:
        # The NAS cache does not hold the set: its files resolve from the
        # Model's definition, as the agent's projection resolves them.
        snapshot.model_objects = [
            ModelStoreObject(sha256=MODEL_ARTIFACT, bytes=1024, unused=own_file_unused),
            ModelStoreObject(sha256=_OTHER_OBJECT, bytes=other, unused=True),
        ]
        snapshot.unused_model_bytes = other + (1024 if own_file_unused else 0)

    sessions, profiles, _nodes, _lifecycle = _load_short_of_disk(
        tmp_path, monkeypatch, None, store=store
    )
    admitted = _admitted_after(sessions, profiles, 30)
    if own_file_unused:
        assert admitted.state == LifecycleState.QUEUED
        assert admitted.current_operation_id is None
    else:
        assert admitted.current_operation_id is not None, admitted.status_reason
        assert admitted.progress["storage_wait_since"] is None


def _only_application(sessions) -> FleetProfileApplication:
    with sessions() as session:
        (application,) = tuple(session.scalars(select(FleetProfileApplication)))
        return application


def _later(profiles, seconds: int) -> None:
    moved = profiles._clock() + timedelta(seconds=seconds)
    profiles._clock = lambda: moved


def test_admission_short_of_disk_asks_for_the_bytes_and_names_what_it_waits_for(
    tmp_path, monkeypatch
) -> None:
    """The parked load asks the collector for exactly the shortfall (it used to
    only retry), shows eviction as its typed blocker, and resumes alone once the
    Spark has room."""

    relief = _Relief("storage.evicting")
    sessions, profiles, nodes, _lifecycle = _load_short_of_disk(
        tmp_path, monkeypatch, relief
    )

    parked = _only_application(sessions)
    assert parked.state == "queued"
    assert parked.current_operation_id is None
    assert parked.progress["admission_pending"] is True
    (blocker,) = cast(list[dict[str, object]], parked.progress["blockers"])
    assert blocker["node_ids"] == [nodes[0]]
    assert parked.progress["storage_wait_since"] is not None
    ((node_id, needed, source),) = relief.asked
    assert (node_id, source) == (nodes[0], "profile-load")
    assert needed > 0

    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        snapshot.disk_free_bytes = snapshot.disk_total_bytes
    _later(profiles, 90)
    for _ in range(6):
        profiles.tick()
        if _only_application(sessions).current_operation_id is not None:
            break
    admitted = _only_application(sessions)
    assert admitted.current_operation_id is not None, admitted.status_reason
    assert admitted.progress["blockers"] == []
    assert admitted.progress["storage_wait_since"] is None


def _free_disk(sessions) -> None:
    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        snapshot.disk_free_bytes = snapshot.disk_total_bytes


def _admitted_after(sessions, profiles, seconds: int) -> FleetProfileApplication:
    for _ in range(6):
        _later(profiles, seconds)
        profiles.tick()
        if _only_application(sessions).current_operation_id is not None:
            break
    return _only_application(sessions)


def test_fresh_settled_insufficient_inventory_ends_admission_and_fresh_request_heals(
    tmp_path,
    monkeypatch,
    postgres_engine,
) -> None:
    """Catches endless storage admission despite a post-demand capacity report."""
    sessions, profiles, nodes, _lifecycle = _load_short_of_disk(
        tmp_path, monkeypatch, None, postgres_engine
    )
    pending = _only_application(sessions)
    assert pending.state == LifecycleState.QUEUED
    since = profiles.application(pending.id).progress.storage_wait_since
    assert since is not None
    # A repeated pre-demand report cannot certify that demand-driven collection ran.
    _later(profiles, 90)
    profiles.tick()
    assert profiles.application(pending.id).state == LifecycleState.QUEUED
    # The next settled report is fresh, but the shortfall remains: keep the exact
    # terminal receipt instead of resetting a wait on every admission attempt.
    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        snapshot.observed_at = profiles._clock()
        snapshot.received_at = profiles._clock()
    _later(profiles, 90)
    profiles.tick()
    ended = profiles.application(pending.id)
    assert ended.state == LifecycleState.FAILED
    assert not ended.progress.admission_pending
    assert ended.current_operation_id is None
    assert any(
        b.code == STORAGE_INSUFFICIENT and b.node_ids == [nodes[0]]
        for b in ended.blockers
    )
    _free_disk(sessions)
    with sessions() as session:
        profile = session.get(FleetProfileApplication, pending.id)
        assert profile is not None
        profile_id = profile.profile_id
    # The old receipt remains evidence. A newly reviewed, authorized intent can fit.
    review = profiles.preview(profile_id)
    resumed = profiles.apply(
        profile_id,
        actor="admin",
        request_key=str(uuid4()),
        reviewed_effects_digest=review.effects_digest,
    )
    assert resumed.state != LifecycleState.FAILED


def test_storage_stall_without_fresh_inventory_replans_once_then_fresh_evidence_ends(
    tmp_path,
    monkeypatch,
) -> None:
    """A transient stall re-plans against current inventory; only a fresh
    collector answer that the shortfall cannot be freed ends the load."""

    relief = _Relief(STORAGE_INSUFFICIENT)
    sessions, profiles, nodes, _lifecycle = _load_short_of_disk(
        tmp_path, monkeypatch, relief
    )
    pending = _only_application(sessions)
    replanned: list[str] = []
    original_replan = profiles._replan_pending_application

    def count_replan(application_id, plan, actor):
        replanned.append(application_id)
        return original_replan(application_id, plan, actor)

    monkeypatch.setattr(profiles, "_replan_pending_application", count_replan)
    _later(profiles, PROFILE_STALL_WINDOW_SECONDS + 1)
    profiles.tick()
    waiting = profiles.application(pending.id)
    assert waiting.state == LifecycleState.QUEUED, waiting.status_reason
    assert waiting.progress.admission_pending
    assert waiting.current_operation_id is None
    assert replanned == [pending.id]
    assert waiting.progress.storage_wait_since == profiles._clock()
    assert all(
        blocker.code != STORAGE_EVICTION_TIMED_OUT
        for blocker in waiting.progress.blockers
    )
    assert waiting.next_attempt_at == profiles._clock() + timedelta(
        seconds=STORAGE_ADMISSION_RETRY_SECONDS
    )
    # No fresh evidence arrived, so a retry before the new window does not
    # re-plan again.
    _later(profiles, STORAGE_ADMISSION_RETRY_SECONDS + 1)
    profiles.tick()
    assert profiles.application(pending.id).state == LifecycleState.QUEUED
    assert replanned == [pending.id]
    # Fresh post-demand evidence that the shortfall cannot be freed ends it
    # with that typed evidence.
    _later(profiles, STORAGE_ADMISSION_RETRY_SECONDS + 1)
    relief.inventory_observed_at = profiles._clock()
    profiles.tick()
    ended = profiles.application(pending.id)
    assert ended.state == LifecycleState.FAILED, ended.status_reason
    assert not ended.progress.admission_pending
    assert any(
        blocker.code == STORAGE_INSUFFICIENT
        and blocker.node_ids == [nodes[0]]
        and blocker.storage is not None
        for blocker in ended.progress.blockers
    )


@pytest.mark.parametrize("observed_skew", [timedelta(minutes=-5), timedelta(minutes=5)])
def test_settled_storage_shortfall_judges_inventory_by_receive_time(
    tmp_path,
    monkeypatch,
    observed_skew,
) -> None:
    """The Spark's collection clock may run five minutes either way; the
    settled-evidence gate compares the Controller's receipt with its wait."""

    sessions, profiles, nodes, _lifecycle = _load_short_of_disk(
        tmp_path, monkeypatch, None
    )
    pending = _only_application(sessions)
    assert pending.state == LifecycleState.QUEUED
    assert profiles.application(pending.id).progress.storage_wait_since is not None
    _later(profiles, 90)
    profiles.tick()
    assert profiles.application(pending.id).state == LifecycleState.QUEUED
    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        snapshot.observed_at = profiles._clock() + observed_skew
        snapshot.received_at = profiles._clock()
    _later(profiles, 90)
    profiles.tick()
    ended = profiles.application(pending.id)
    assert ended.state == LifecycleState.FAILED, ended.status_reason
    assert not ended.progress.admission_pending
    assert any(
        blocker.code == STORAGE_INSUFFICIENT and blocker.node_ids == [nodes[0]]
        for blocker in ended.blockers
    )


def test_active_storage_relief_waits_then_settled_shortfall_ends(
    tmp_path,
    monkeypatch,
) -> None:
    """A paused collector can recover within the bound and settle its shortfall."""

    relief = _Relief(STORAGE_INSUFFICIENT, paused=True)
    sessions, profiles, _nodes, _lifecycle = _load_short_of_disk(
        tmp_path, monkeypatch, relief
    )
    pending = _only_application(sessions)
    _later(profiles, PROFILE_STALL_WINDOW_SECONDS - 120)
    profiles.tick()
    assert profiles.application(pending.id).state == LifecycleState.QUEUED
    relief.paused = False
    relief.inventory_observed_at = profiles._clock()
    _later(profiles, 90)
    profiles.tick()
    assert profiles.application(pending.id).state == LifecycleState.FAILED


@pytest.mark.parametrize("paused", [False, True])
@pytest.mark.parametrize("code", [STORAGE_EVICTING, STORAGE_INSUFFICIENT])
def test_storage_wait_replans_without_measured_progress_after_restart(
    tmp_path, monkeypatch, postgres_engine, code, paused
) -> None:
    """Catches eviction reports resetting the durable wait on each fresh
    inventory, and a stall ending a load the collector has not proven stuck."""

    relief = _Relief(code, paused=paused)
    sessions, profiles, nodes, _lifecycle = _load_short_of_disk(
        tmp_path, monkeypatch, relief, postgres_engine
    )
    parked = profiles.application(_only_application(sessions).id)
    since = parked.progress.storage_wait_since
    assert since is not None
    for seconds in (60, 120):
        _later(profiles, seconds)
        with sessions.begin() as session:
            snapshot = session.scalar(select(NodeInventorySnapshot))
            assert snapshot is not None
            snapshot.observed_at = profiles._clock()
            snapshot.received_at = profiles._clock()
        # A new service reads the persisted progress, without in-memory history.
        profiles = FleetProfileService(
            sessions,
            clock=profiles._clock,
            switch_adapter=profiles._switch_adapter,
            cache_resolver=profiles._cache_resolver,
            assessment_provider=profiles._assessment_provider,
        )
        profiles.bind_storage_relief(relief)
        profiles.tick()
        observed = profiles.application(parked.id)
        assert observed.progress.storage_wait_since == since
    # One silent stall window later the load is still queued: it re-plans
    # against current inventory and starts a new wait window.
    _later(profiles, PROFILE_STALL_WINDOW_SECONDS)
    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        snapshot.observed_at = profiles._clock()
        snapshot.received_at = profiles._clock()
    profiles = FleetProfileService(
        sessions,
        clock=profiles._clock,
        switch_adapter=profiles._switch_adapter,
        cache_resolver=profiles._cache_resolver,
        assessment_provider=profiles._assessment_provider,
    )
    profiles.bind_storage_relief(relief)
    profiles.tick()
    observed = profiles.application(parked.id)
    assert observed.state == LifecycleState.QUEUED, observed.status_reason
    assert observed.progress.admission_pending
    assert observed.current_operation_id is None
    assert observed.progress.storage_wait_since == profiles._clock()
    assert observed.next_attempt_at is not None
    blocker = next(
        item for item in observed.progress.blockers if item.code in STORAGE_WAIT_CODES
    )
    assert blocker.code in {STORAGE_EVICTING, STORAGE_INSUFFICIENT}
    assert blocker.node_ids == list(nodes)
    assert blocker.storage is not None
    assert blocker.storage.required_free_bytes > blocker.storage.available_bytes


def test_storage_wait_extends_only_when_measured_available_bytes_increase(
    tmp_path, monkeypatch, postgres_engine
) -> None:
    """Catches expiring a reclaim that advances bytes, or treating retries as progress."""

    relief = _Relief(STORAGE_EVICTING)
    sessions, profiles, _nodes, lifecycle = _load_short_of_disk(
        tmp_path, monkeypatch, relief, postgres_engine
    )
    application_id = _only_application(sessions).id
    _later(profiles, PROFILE_STALL_WINDOW_SECONDS - 1)
    # Exercise the real collector's typed bytes: the agent's reclaim raised the
    # raw free disk by one byte. (A newly unused byte the store scan cannot
    # attribute may be the load's own file: no progress the load can count.)

    assert lifecycle is not None
    collector = UnusedStorageCollector(
        sessions,
        lifecycle=lifecycle,
        clock=profiles._clock,
        demands=StorageDemands(profiles._clock),
    )
    profiles.bind_storage_relief(collector.relief_for_spark)
    with sessions.begin() as session:
        snapshot = session.scalar(select(NodeInventorySnapshot))
        assert snapshot is not None
        snapshot.disk_free_bytes += 1
        snapshot.observed_at = profiles._clock()
        snapshot.received_at = profiles._clock()
    profiles.tick()
    progressing = profiles.application(application_id)
    assert progressing.state == LifecycleState.QUEUED
    assert progressing.progress.storage_wait_since == profiles._clock()
    _free_disk(sessions)
    admitted = _admitted_after(sessions, profiles, 61)
    assert admitted.current_operation_id is not None, admitted.status_reason
    assert admitted.progress["storage_wait_since"] is None

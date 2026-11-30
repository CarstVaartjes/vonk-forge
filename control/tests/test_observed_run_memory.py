"""Admission bounds a recipe's load by what its runs really used."""

from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy import inspect as sa_inspect
from vonk_forge_contracts.qualification_status import (
    PublishedMeasuredMemory,
    PublishedRoleMemory,
)

from vonk_agent_protocol.failure_evidence import FailureDiagnostics, FailureLogTail
from vonk_agent_protocol.lifecycle_vocabulary import (
    ResourceBlockerCode,
    RunAdmissionCode,
)
from vonk_agent_protocol.state_machines import RunState
from vonk_agent_protocol.swap import GIB
from vonk_agent_protocol.telemetry import TelemetrySample
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.catalog.entities import CatalogEntityService
from vonk_control.catalog.revision_contract import read_shared_recipe
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import (
    InstallationNode,
    MeasuredRolePeak,
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
    RunNode,
)
from vonk_control.models.jobs import Job
from vonk_control.models.telemetry import (
    FleetEventCursor,
    FleetStreamEvent,
    NodeTelemetrySample,
)
from vonk_control.run_switch_contract.requests import SparkGroup, SparkGroupNode
from vonk_control.run_switch_operations.planning_helpers import PlanInventory
from vonk_control.run_switch_operations.service import RunSwitchOperationService
from vonk_control.runs.admission import RunAdmissionService
from vonk_control.runs.observed_memory import observed_role_peaks
from vonk_control.telemetry.samples import TelemetryRepository

from .test_load_phase_swap_admission import _FREE as _LIVE_FREE
from .test_load_phase_swap_admission import (
    _accept,
    _codes,
    _inventory,
    _observe_rise,
    _swap,
    _swap_wait,
    _world,
)
from .test_run_admission import setup

# The fixture Spark: 300 bytes free at admission, a declared peak of 225 and a
# 50-byte platform floor, so the declaration alone fits with 25 to spare.
_FREE = 300
_FLOOR = 50


def _report(sessions, node, observed_at, lowest_available):
    """One telemetry sample from the Spark while its run serves."""
    TelemetryRepository(sessions, clock=lambda: observed_at).record_batch(
        node,
        (
            TelemetrySample.model_validate_json(
                canonical_message(
                    {
                        "boot_id": str(uuid4()),
                        "observed_at": observed_at,
                        "memory_total_bytes": 1000,
                        "memory_available_bytes": lowest_available,
                        "disk_total_bytes": None,
                        "disk_free_bytes": None,
                        "gpu_utilization_percent": None,
                        "gpu_memory_total_bytes": None,
                        "gpu_memory_free_bytes": None,
                    }
                )
            ),
        ),
    )


def _serve(sessions, now, node, installation, *, lowest_available, other_claim=None):
    """Admit one run, report telemetry while it serves, then stop it."""
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=_FLOOR
    )
    run_id = service.accept_run(
        service.plan_run(installation, alias="qwen", now=now), actor="admin", now=now
    )
    if other_claim is not None:
        owner_kind, state = other_claim
        with sessions.begin() as session:
            session.add(
                ResourceReservation(
                    node_id=node,
                    kind="unified-memory",
                    resource_key="other",
                    amount_bytes=1,
                    owner_kind=owner_kind,
                    owner_id=str(uuid4()),
                    state=state,
                    plan_digest="f" * 64,
                    created_at=now,
                )
            )
    _report(sessions, node, now + timedelta(seconds=1), lowest_available)
    with sessions.begin() as session:
        run = session.get(RecipeRun, run_id)
        assert run is not None
        run.state = "stopped"
        run.stopped_at = now
        rank = session.scalar(select(RunNode).where(RunNode.run_id == run_id))
        assert rank is not None
        rank.state = "stopped"
        observed = rank.observed_memory_bytes
        for claim in session.scalars(
            select(ResourceReservation).where(ResourceReservation.state == "active")
        ):
            claim.state = "released"
            claim.released_at = now
    return service, observed


def test_a_run_over_its_declaration_is_bounded_by_held_swap_then_live_memory(
    tmp_path, postgres_engine
) -> None:
    """Catches admission trusting a declaration that real use already exceeded.

    The 2026-10-11 freeze: a recipe whose declared peak fit with a thin margin
    really used more, and the Spark thrashed. The whole-run peak no longer
    raises the reservation (a swap-backed load poisoned its content that way,
    2026-10-28). What protects a second load beside it today: while the first
    still loads, its admitted rise holds the swap; once it runs, its real use
    is in the Spark's live occupied memory.
    """
    steady, real = 50 * GIB, 80 * GIB
    sessions, now, node, installation, service = _world(
        tmp_path, postgres_engine, steady
    )
    at = _observe_rise(
        sessions, service, installation, node, now, steady=steady, rise=real - steady
    )
    _inventory(sessions, at, node, swap=_swap(64))
    first = _accept(
        sessions, service, service.plan_run(installation, alias="a", now=at), at
    )
    with sessions.begin() as session:
        session.execute(
            update(RunNode)
            .where(RunNode.run_id == first)
            .values(state=RunState.STARTING)
        )
    _swap_wait(service.plan_run(installation, alias="b", now=at))

    running = at + timedelta(seconds=1)
    with sessions.begin() as session:
        session.execute(
            update(RunNode)
            .where(RunNode.run_id == first)
            .values(state=RunState.RUNNING)
        )
    _inventory(sessions, running, node, free=_LIVE_FREE - real, swap=_swap(64))
    second = service.plan_run(installation, alias="b", now=running)
    assert not second.allowed
    assert RunAdmissionCode.INSUFFICIENT_MEMORY in _codes(second)
    assert ResourceBlockerCode.DEMAND_EXCEEDS_CAPACITY not in _codes(second)


def test_real_use_below_the_declaration_never_loosens_admission(tmp_path) -> None:
    """Catches a served run's lighter use shrinking the creator's contract."""
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    service, observed = _serve(
        sessions, now, node, installation, lowest_available=_FREE - 100
    )
    assert observed == 100

    plan = service.plan_run(installation, alias="qwen", now=now)
    assert plan.allowed
    assert plan.nodes[0].required_memory_bytes == 225


@pytest.mark.parametrize("freed", [0, 64])
def test_memory_free_as_at_admission_is_no_use_and_the_upload_succeeds(
    tmp_path, freed
) -> None:
    """Catches telemetry refused with HTTP 500 while a run holds its claim.

    2026-11-05: an LTX job exited on spark-aaaa while its claim was still
    active. The Spark then reported more free memory than at admission, the
    peak came out negative (-35913728 bytes), and the measured-peak insert hit
    ``ck_measured_role_peaks_values``: the upload was refused with HTTP 500
    on every retry until the batch was dropped. Equal or more free memory is
    no use at all.
    """
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    _, observed = _serve(
        sessions, now, node, installation, lowest_available=_FREE + freed
    )
    assert observed is None
    with sessions() as session:
        assert session.scalars(select(MeasuredRolePeak)).all() == []


@pytest.mark.parametrize(
    ("other_claim", "attributed"),
    [(("recipe-build", "active"), False), (("fleet-profile", "promised"), True)],
)
def test_only_a_sole_active_claim_owner_is_charged_with_the_use(
    tmp_path, other_claim, attributed
) -> None:
    """Catches charging a builder's memory to the run, or ignoring a run whose
    neighbour holds only a promise (no memory until its own run starts)."""
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    _, observed = _serve(
        sessions,
        now,
        node,
        installation,
        lowest_available=_FREE - 280,
        other_claim=other_claim,
    )
    assert observed == (280 if attributed else None)


def test_a_job_run_records_its_peak_and_admission_reads_it(tmp_path) -> None:
    """Catches job runs being left out of the one observed-peak mechanism.

    A job recipe's run holds the sole memory claim like a serving run; a sample
    landing during the job writes its (content, role) peak, the same row
    admission reads for any run of that content.
    """
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE, job=True)
    service, observed = _serve(
        sessions, now, node, installation, lowest_available=_FREE - 280
    )
    assert observed == 280
    role = service.plan_run(installation, alias="qwen", now=now).nodes[0].role
    with sessions() as session:
        digest = session.scalars(
            select(CatalogDocumentRevision.content_digest).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        ).one()
        assert observed_role_peaks(session, digest) == {role: 280}


def test_a_runs_real_use_outlives_its_collected_history(tmp_path) -> None:
    """Catches the observed peak leaving with the run's or installation's rows.

    Terminal history is collected a day after a run ends (its rank rows go
    with it), and an uninstalled installation's with its catalog revision
    (as catalog_revision_collection deletes them). The peak belongs to the
    recipe content, so it survives both.
    """
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    service, observed = _serve(
        sessions, now, node, installation, lowest_available=_FREE - 280
    )
    assert observed == 280
    role = service.plan_run(installation, alias="qwen", now=now).nodes[0].role
    with sessions() as session:
        digest = session.scalars(
            select(CatalogDocumentRevision.content_digest).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        ).one()
    with sessions.begin() as session:
        session.execute(delete(RunNode))
        session.execute(delete(RecipeRun))
        session.execute(delete(InstallationNode))
        session.execute(delete(RecipeInstallation))

    with sessions() as session:
        assert observed_role_peaks(session, digest) == {role: 280}


def test_a_running_run_without_a_row_gets_it_from_its_next_sample(tmp_path) -> None:
    """Catches a missing measured row staying missing while its run serves.

    A table that is empty (a fresh deploy) is a miss, not a gap to fill from
    history: the run's next qualifying sample writes the row.
    """
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=_FLOOR
    )
    service.accept_run(
        service.plan_run(installation, alias="qwen", now=now), actor="admin", now=now
    )
    with sessions() as session:
        digest = session.scalars(
            select(CatalogDocumentRevision.content_digest).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        ).one()
        assert observed_role_peaks(session, digest) == {}
    _report(sessions, node, now + timedelta(seconds=1), _FREE - 120)
    with sessions() as session:
        assert list(observed_role_peaks(session, digest).values()) == [120]
    with sessions.begin() as session:
        session.execute(delete(MeasuredRolePeak))
    _report(sessions, node, now + timedelta(seconds=2), _FREE - 120)
    with sessions() as session:
        assert list(observed_role_peaks(session, digest).values()) == [120]


def _run_node_events(sessions) -> list[int]:

    with sessions() as session:
        return [
            event.payload["observed_memory_bytes"]
            for event in session.scalars(
                select(FleetStreamEvent).order_by(FleetStreamEvent.id)
            )
            if event.entity_kind == "run-node"
        ]


def _admit_run(sessions, now, node, installation) -> str:
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=_FLOOR
    )
    return service.accept_run(
        service.plan_run(installation, alias="qwen", now=now), actor="admin", now=now
    )


def test_a_raised_peak_emits_one_run_node_event_and_a_lower_one_none(
    tmp_path,
) -> None:
    """Catches the conditional peak UPDATE losing its Fleet event (or doubling it)."""
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    _admit_run(sessions, now, node, installation)
    _report(sessions, node, now + timedelta(seconds=1), _FREE - 100)
    assert _run_node_events(sessions) == [100]
    _report(sessions, node, now + timedelta(seconds=2), _FREE - 100)
    _report(sessions, node, now + timedelta(seconds=3), _FREE - 40)
    assert _run_node_events(sessions) == [100]
    _report(sessions, node, now + timedelta(seconds=4), _FREE - 150)
    assert _run_node_events(sessions) == [100, 150]


def test_an_unrenderable_run_node_event_is_a_cursor_hole_not_a_refusal(
    tmp_path,
) -> None:
    """Catches a rank whose stored diagnostics break the payload refusing telemetry."""

    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    run_id = _admit_run(sessions, now, node, installation)
    empty = FailureLogTail(text="", truncated=False, dropped_bytes=0, dropped_lines=0)

    diagnostics = FailureDiagnostics(
        collected_at=now.isoformat(),
        phase="unknown",
        category="unknown",
        stdout=empty,
        stderr=empty,
        versions=[],
        sandbox=[],
        storage=[],
        preflight=[],
        collector_errors=[],
    ).model_dump(mode="json")
    with sessions.begin() as session:
        rank = session.scalar(select(RunNode).where(RunNode.run_id == run_id))
        assert rank is not None
        rank.observation_failure_diagnostics = diagnostics

    _report(sessions, node, now + timedelta(seconds=1), _FREE - 100)

    with sessions() as session:
        assert session.scalar(select(NodeTelemetrySample.id)) is not None
        rank = session.scalar(select(RunNode).where(RunNode.run_id == run_id))
        assert rank is not None
        assert rank.observed_memory_bytes == 100
        events = list(session.scalars(select(FleetStreamEvent.id)))
        last_id = session.scalar(select(FleetEventCursor.last_id))
    assert _run_node_events(sessions) == []
    assert last_id is not None
    assert last_id > max(events)


def _batch(sessions, node, start, availables):
    """One batch of contract-valid samples, one second apart."""
    boot = str(uuid4())
    samples = tuple(
        TelemetrySample.model_validate_json(
            canonical_message(
                {
                    "boot_id": boot,
                    "observed_at": start + timedelta(seconds=offset),
                    "memory_total_bytes": 1000,
                    "memory_available_bytes": available,
                    "disk_total_bytes": None,
                    "disk_free_bytes": None,
                    "gpu_utilization_percent": None,
                    "gpu_memory_total_bytes": None,
                    "gpu_memory_free_bytes": None,
                }
            )
        )
        for offset, available in enumerate(availables)
    )
    return TelemetryRepository(
        sessions, clock=lambda: start + timedelta(seconds=len(samples))
    ).record_batch(node, samples)


def _stored_samples(sessions) -> int:

    with sessions() as session:
        return len(session.scalars(select(NodeTelemetrySample)).all())


def test_edge_samples_beside_a_sole_claim_are_all_stored(tmp_path) -> None:
    """Catches a valid edge sample refused because a run holds the only claim.

    Zero, equal to admission, above admission and the contract maximum are all
    valid reports; only the zero one is also a use (everything was taken).
    """
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    _admit_run(sessions, now, node, installation)
    views = _batch(
        sessions, node, now + timedelta(seconds=1), [0, _FREE, _FREE + 1, 1000]
    )
    assert len(views) == 4
    assert _stored_samples(sessions) == 4


def test_a_failing_attribution_never_refuses_the_samples(
    tmp_path, monkeypatch, caplog
) -> None:
    """Catches derived memory bookkeeping failing the sample-ingest transaction.

    2026-11-05: a CHECK failure in the attribution refused every upload with
    HTTP 500 until the Spark dropped the batch. Whatever the attribution
    raises, the samples commit and only the attribution is lost.
    """

    def violating_peak(session, _run, role, _peak):
        # The real write order: the rank's peak was raised (and its event
        # staged) before the measured-peak row hits its CHECK.
        session.execute(
            insert(MeasuredRolePeak).values(
                content_sha256="d" * 64, role=role, peak_bytes=-1
            )
        )

    monkeypatch.setattr(
        "vonk_control.runs.observed_memory._raise_measured_peak", violating_peak
    )
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    run_id = _admit_run(sessions, now, node, installation)
    _batch(sessions, node, now + timedelta(seconds=1), [_FREE - 100])
    _batch(sessions, node, now + timedelta(seconds=10), [_FREE - 100])
    assert _stored_samples(sessions) == 2
    with sessions() as session:
        rank = session.scalar(select(RunNode).where(RunNode.run_id == run_id))
        assert rank is not None
        assert rank.observed_memory_bytes is None
        assert session.scalars(select(MeasuredRolePeak)).all() == []
    assert _run_node_events(sessions) == []
    assert (
        sum("attribution skipped" in item.getMessage() for item in caplog.records) == 1
    )


def test_a_fresh_sample_after_a_non_positive_one_is_still_attributed(
    tmp_path,
) -> None:
    """Catches a non-positive report poisoning the run's later attribution."""
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    run_id = _admit_run(sessions, now, node, installation)
    _report(sessions, node, now + timedelta(seconds=1), _FREE + 10)
    with sessions() as session:
        assert session.scalars(select(MeasuredRolePeak)).all() == []
    _report(sessions, node, now + timedelta(seconds=2), _FREE - 120)
    with sessions() as session:
        rank = session.scalar(select(RunNode).where(RunNode.run_id == run_id))
        assert rank is not None
        assert rank.observed_memory_bytes == 120
        assert [
            row.peak_bytes for row in session.scalars(select(MeasuredRolePeak))
        ] == [120]


def _publish_measured(
    sessions, installation, now, peak, *, exceeds=False, declared=225
):
    """The signed catalog's measured steady peak for the installation's one role."""

    with sessions() as session:
        revision = session.scalars(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        ).one()
        key = (revision.publisher, revision.slug, revision.content_digest)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=_FLOOR
    )
    role = service.plan_run(installation, alias="qwen", now=now).nodes[0].role
    CatalogEntityService(sessions, clock=lambda: now).record_published_facts(
        {},
        {},
        {},
        {
            key: PublishedMeasuredMemory(
                roles=(
                    PublishedRoleMemory(
                        role=role,
                        peak_bytes=declared if exceeds else peak,
                        measured_peak_bytes=peak,
                        exceeds_admission_maximum=exceeds,
                    ),
                )
            )
        },
    )
    return service


@pytest.mark.parametrize(
    ("measured", "allowed", "required"), [(280, False, 280), (100, True, 100)]
)
def test_admission_uses_the_published_measured_steady_peak(
    tmp_path, measured, allowed, required
) -> None:
    """Catches admission ignoring the hardware measurement the catalog publishes.

    With a neighbour's 20 bytes claimed, the declared 225 plus the 50-byte
    floor fits the 300 free bytes; a measured steady peak of 280 does not
    (stricter), and 100 leaves room (looser).
    """
    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    with sessions.begin() as session:
        session.add(
            ResourceReservation(
                node_id=node,
                kind="unified-memory",
                resource_key="neighbour",
                amount_bytes=20,
                owner_kind="recipe-build",
                owner_id=str(uuid4()),
                state="active",
                plan_digest="f" * 64,
                created_at=now,
            )
        )
    service = _publish_measured(sessions, installation, now, measured)
    plan = service.plan_run(installation, alias="qwen", now=now)
    assert plan.allowed is allowed
    assert plan.nodes[0].required_memory_bytes == required
    if not allowed:
        assert RunAdmissionCode.INSUFFICIENT_MEMORY in _codes(plan)


def test_a_measurement_over_the_admission_maximum_keeps_the_declared_peak(
    tmp_path,
) -> None:
    """Catches admission trusting a measurement the catalog says it cannot admit."""
    sessions, now, _, installation = setup(tmp_path, free_memory=_FREE)
    service = _publish_measured(sessions, installation, now, 900, exceeds=True)
    plan = service.plan_run(installation, alias="qwen", now=now)
    assert plan.allowed
    assert plan.nodes[0].required_memory_bytes == 225
    warning = next(
        item
        for item in plan.nodes[0].warnings
        if "more than can be admitted" in item.detail
    )
    assert "admitting on the declared 225 bytes" in warning.detail


def test_a_delivered_measurement_leaves_a_running_run_untouched(tmp_path) -> None:
    """Catches a sync-delivered measurement re-planning or stopping live work.

    After the measurement is recorded, a planning review of the same recipe runs
    (the path that reads it); the running run's rows, reservations and Jobs are
    exactly as admitted.
    """

    sessions, now, node, installation = setup(tmp_path, free_memory=_FREE)
    _admit_run(sessions, now, node, installation)

    def rows(model):
        with sessions() as session:
            return sorted(
                repr(
                    {
                        attribute.key: getattr(item, attribute.key)
                        for attribute in sa_inspect(model).column_attrs
                    }
                )
                for item in session.scalars(select(model))
            )

    def state():
        return [rows(model) for model in (RecipeRun, RunNode, ResourceReservation, Job)]

    before = state()
    assert before[0]
    assert before[2]
    service = _publish_measured(sessions, installation, now, 280)
    review = service.plan_run(installation, alias="another", now=now)
    assert review.nodes[0].required_memory_bytes == 280
    assert state() == before


# The contracts' option-memory vector: its ``images`` choice replaces the
# entrypoint's memory block, ``text-only`` (the default) runs on the role's own.
_OWN_MEMORY = {"vision": "images"}
_DEFAULT_LAUNCH = {"vision": "text-only"}


def _option_world(tmp_path, choices):
    """The role declares 225 bytes; the ``images`` choice declares 100."""

    return setup(
        tmp_path,
        free_memory=_FREE,
        example="recipe-option-memory.json",
        option_choices=choices,
        choice_peak_bytes=100,
    )


def _recipe_revision(sessions) -> CatalogDocumentRevision:
    with sessions() as session:
        return session.scalars(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        ).one()


@pytest.mark.parametrize(
    ("choices", "demand", "second_allowed"),
    [(_OWN_MEMORY, 100, True), (_DEFAULT_LAUNCH, 225, False)],
)
def test_a_choice_with_its_own_memory_runs_beside_another_workload(
    tmp_path, choices, demand, second_allowed
) -> None:
    """Catches admission charging a choice the role's default envelope.

    inkling's ``shared`` preset ("beside another model") inherited its 1M
    default's peak, so it was never placed next to another model. With 300
    bytes free and a 50-byte floor, two 100-byte runs share the Spark and two
    225-byte ones do not; the running run holds its own choice's demand.
    """
    sessions, now, _node, installation = _option_world(tmp_path, choices)
    service = RunAdmissionService(
        sessions, inventory_max_age=300, memory_floor_bytes=_FLOOR
    )
    first = service.plan_run(installation, alias="a", now=now)
    assert first.allowed
    run_id = service.accept_run(first, actor="admin", now=now)
    with sessions() as session:
        held = session.scalars(
            select(ResourceReservation.amount_bytes).where(
                ResourceReservation.owner_id == run_id,
                ResourceReservation.kind == "unified-memory",
            )
        ).all()
        reserved = session.scalars(
            select(RunNode.reserved_memory_bytes).where(RunNode.run_id == run_id)
        ).all()
    assert held == [demand]
    assert reserved == [demand]

    second = service.plan_run(installation, alias="b", now=now)
    assert second.allowed is second_allowed
    # Refused only for memory: the first run's claim leaves no room for it.
    assert _codes(second) == (
        set() if second_allowed else {ResourceBlockerCode.RESIDENT_USAGE_UNKNOWN}
    )


@pytest.mark.parametrize(
    ("choices", "demand"), [(_OWN_MEMORY, 100), (_DEFAULT_LAUNCH, 280)]
)
def test_a_measured_peak_speaks_only_for_the_default_launch(
    tmp_path, choices, demand
) -> None:
    """Catches the default launch's measurement overriding a choice's own peak.

    The sweep measures the default launch only. Run admission and the
    run/switch fit (profile loads) both admit the ``images`` choice on its own
    100 bytes and the default on the measured 280.
    """
    sessions, now, node, installation = _option_world(tmp_path, choices)
    admission = _publish_measured(sessions, installation, now, 280)
    plan = admission.plan_run(installation, alias="qwen", now=now)
    assert plan.nodes[0].required_memory_bytes == demand

    switch = RunSwitchOperationService(
        sessions, clock=lambda: now, memory_floor_bytes=_FLOOR
    )
    revision = _recipe_revision(sessions)
    with sessions() as session:
        _model, model_documents, _reasons = switch._resolve_documents(
            session,
            revision,
            read_shared_recipe(revision).models[0].model.content_sha256,
            requested_recipe_digest=revision.content_digest,
        )
        _freshness, fit, _blockers, _warnings, _shortfalls = switch._fit(
            session,
            revision,
            SparkGroup(
                nodes=[
                    SparkGroupNode(
                        node_id=node, rank=0, role="entrypoint", endpoint_owner=True
                    )
                ]
            ),
            now=now,
            inventory=PlanInventory(session, now=now, maximum_age_seconds=300),
            excluded_run_ids=(),
            option_choices=choices,
            model_documents=model_documents,
        )
    assert [item.memory_required_bytes for item in fit.nodes] == [demand]


@pytest.mark.parametrize(
    ("choices", "recorded"), [(_OWN_MEMORY, {}), (_DEFAULT_LAUNCH, {"entrypoint": 120})]
)
def test_only_a_default_launch_raises_the_contents_observed_peak(
    tmp_path, choices, recorded
) -> None:
    """Catches a choice's own use raising the row every default launch reads.

    The rank keeps what its run used either way; the content's row (keyed by
    content and role) only ever rises, so one ``images`` run would otherwise
    bound every later default launch by the choice's use.
    """
    sessions, now, node, installation = _option_world(tmp_path, choices)
    _, observed = _serve(
        sessions, now, node, installation, lowest_available=_FREE - 120
    )
    assert observed == 120
    with sessions() as session:
        digest = _recipe_revision(sessions).content_digest
        assert observed_role_peaks(session, digest) == recorded

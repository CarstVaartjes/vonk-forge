"""Retiring an exhausted order never certifies that its physical effect stopped."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import select

from tests.token_support import TokenCodec
from vonk_agent_protocol.agent_operations import AgentFailureKind, AgentFailureResult
from vonk_agent_protocol.contracts import AgentResult
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitOwnerKind
from vonk_agent_protocol.state_machines import InstallationState, ReservationState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.agent_jobs.contracts import (
    OperatorRetirementRefused,
    StaleAgentAttempt,
)
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.models.execution import (
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
)
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.operation_api.durable import durable_operation_services
from vonk_control.recipe_operations.lifecycle_contract import (
    RecipeOperationCancellationResult,
    RecipeOperationResult,
)
from vonk_control.recipe_operations.operation_worker import RecipeOperationWorker
from vonk_control.recipe_operations.service import RecipeOperationService
from vonk_control.recovery_policy import RecoveryPolicy
from vonk_control.runs.admission import RunAdmissionBusy
from vonk_control.stored.rows import read_row_column
from vonk_control.waits.due import DueWaitBackstop, WaitSource

from .agent_fences import fenced_attempt, fenced_operation
from .non_blocking import assert_ended_without_blocking
from .preflight_fixtures import record_passing_preflight
from .recipe_operations_support import (
    NOW,
    _required,
    installed_recipe,
    setup_services,
    start_evidence,
)
from .runtime_identity_support import claim_agent
from .runtime_image_fixtures import refresh_inventory

#: The stored word of an order or job that waits for a person.
PARKED = "needs-operator"


class QuietRoutes:
    def publish_run(self, run_id):
        raise AssertionError(f"retired run must not be published: {run_id}")

    def maintain(self):
        return False


class DueRetirementWorker:
    def __init__(self, sessions, lifecycle, clock):
        self.progressed = False

        def advance(key, wait):
            self.progressed = lifecycle.redrive(str(key[0])) or self.progressed

        self.backstop = DueWaitBackstop(
            sessions,
            [WaitSource(Job, frozenset({WaitOwnerKind.RECIPE_OPERATION}), advance)],
            clock=clock,
        )

    def tick(self):
        self.progressed = False
        self.backstop.tick()
        return self.progressed


def _result(claim, evidence, *, state="succeeded"):
    return AgentResult.model_validate_json(
        canonical_message(
            {
                "fence": claim.fence,
                "state": state,
                "result": evidence,
            }
        )
    )


def _parked_start(tmp_path: Path, engine):
    sessions, lifecycle, _queue, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=engine
    )
    installed = installed_recipe(
        lifecycle, mapping_id, build_id, nodes, request_id="retirement-install"
    )
    jobs = AgentJobService(sessions, clock=lambda: NOW)
    jobs.set_result_consumer(lifecycle.consume_agent_result)
    lifecycle._agent_jobs = jobs
    plan = lifecycle.preview_run(installed.owner_id, "retirement")
    started = lifecycle.start(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id="retirement-start"
    )
    claim = claim_agent(
        jobs,
        nodes[0],
        "serial-0",
    )
    assert claim is not None
    with sessions.begin() as session:
        operation = session.get(AgentOperation, fenced_operation(sessions, claim).id)
        parent = session.get(Job, started.id)
        attempt = session.scalar(
            select(AgentOperationAttempt).where(
                AgentOperationAttempt.operation_id
                == fenced_operation(sessions, claim).id
            )
        )
        assert operation is not None
        assert parent is not None
        assert attempt is not None
        operation.current_attempt = RecoveryPolicy().max_failures
        operation.state = PARKED
        attempt.attempt = operation.current_attempt
        attempt.lease_deadline = NOW - timedelta(seconds=1)
        parent.state = PARKED
    claim = claim.model_copy(
        update={
            "attempt": RecoveryPolicy().max_failures,
            "deadline": NOW - timedelta(seconds=1),
        }
    )
    projection = durable_operation_services(
        sessions,
        tmp_path / "routes",
        clock=lambda: NOW,
        cursors=TokenCodec(b"k" * 32).cursor_codec(),
    )
    return sessions, lifecycle, jobs, projection, started, claim


@pytest.mark.parametrize("use_backstop", [False, True])
def test_retirement_preserves_uncertain_capacity_until_exact_stop(
    tmp_path: Path, postgres_engine, use_backstop
) -> None:
    sessions, lifecycle, jobs, projection, started, claim = _parked_start(
        tmp_path, postgres_engine
    )
    assert projection.retire_job is not None
    projection.retire_job(started.id)
    with sessions() as session:
        run = session.get(RecipeRun, started.owner_id)
        reservation = session.scalar(
            select(ResourceReservation).where(
                ResourceReservation.owner_kind == "run",
                ResourceReservation.owner_id == started.owner_id,
            )
        )
        assert run is not None
        assert reservation is not None
        assert run.state == "starting"
        assert reservation.state == "active"
        assert reservation.released_at is None
        old_operation = session.get(
            AgentOperation, fenced_operation(sessions, claim).id
        )
        assert old_operation is not None
        evidence = start_evidence(old_operation.payload)
        ordinal = old_operation.workload_intent_ordinal

    # A delayed start success is historical evidence, never permission to
    # resurrect the retired run or give its unobserved memory to a replacement.
    late = _result(claim, evidence)
    with pytest.raises(StaleAgentAttempt):
        jobs.record_result(late)
    assert jobs.record_late_result(late)

    # Reconstruct both worker-facing services after the API transaction has
    # committed: cleanup cannot depend on an in-process notification.
    now = [NOW + timedelta(seconds=6)]
    restarted_jobs = AgentJobService(sessions, clock=lambda: now[0])
    restarted = RecipeOperationService(
        sessions,
        install_admission=lifecycle._install_admission,
        run_admission=lifecycle._run_admission,
        agent_jobs=restarted_jobs,
        clock=lambda: now[0],
    )
    restarted_jobs.set_result_consumer(restarted.consume_agent_result)
    withdrawals = []

    def unavailable_once(run_id):
        # The acceptance pass and the first due pass both find the route
        # publication unavailable; later passes succeed.
        withdrawals.append(run_id)
        if len(withdrawals) <= 2:
            raise OSError("route publication temporarily unavailable")

    restarted._route_withdrawer = unavailable_once
    worker = RecipeOperationWorker(
        sessions,
        QuietRoutes(),
        clock=lambda: now[0],
        retirement_cleanup=restarted.reconcile_retired_operations,
        stop_admission_cleanup=restarted.reconcile_pending_service_stops,
    )
    if use_backstop:
        worker = DueRetirementWorker(sessions, restarted, lambda: now[0])
    assert worker.tick()
    with sessions() as session:
        accepted = session.scalar(select(Job).where(Job.kind == "recipe.stop"))
        assert accepted is not None
        assert accepted.state == "running"
        accepted_id = accepted.id
        assert accepted.payload.get("phases") is None
        assert "route publication temporarily unavailable" in (
            accepted.status_reason or ""
        )
        retired = session.get(Job, started.id)
        assert retired is not None
        assert accepted_id in (retired.status_reason or "")
        assert "next reconciliation" in (retired.status_reason or "")
    now[0] += timedelta(seconds=4)
    assert not worker.tick()
    with sessions() as session:
        before_due = session.get(Job, accepted_id)
        assert before_due is not None
        assert before_due.state == "running"
        assert before_due.payload["workload_intent_ordinal"] == ordinal
        assert before_due.payload.get("phases") is None
        assert (
            session.scalar(
                select(AgentOperation.id).where(
                    AgentOperation.parent_job_id == accepted_id
                )
            )
            is None
        )
    now[0] += timedelta(seconds=2)
    # A due pass whose withdrawal is unavailable defers the accepted Stop by
    # five seconds. That is a wait, not progress.
    assert restarted.reconcile_pending_service_stops() is False
    assert len(withdrawals) == 2
    now[0] += timedelta(seconds=6)
    # Two workers recovering the same durable handoff may race. The bounded
    # accepted Stop continuation retains one original child and request.
    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = tuple(
            workers.map(
                lambda _: (
                    DueRetirementWorker(sessions, restarted, lambda: now[0]).tick()
                    if use_backstop
                    else restarted.reconcile_pending_service_stops()
                ),
                range(2),
            )
        )
    assert len(outcomes) == 2
    # The guarantee: at most one dispatch, never a second child. A racing pass
    # may find the node keys busy and defer by five seconds (the loser, or the
    # only dispatcher), so one serial pass after the wake-up completes it.
    with sessions() as session:
        assert (
            len(
                tuple(
                    session.scalars(
                        select(AgentOperation.id).where(
                            AgentOperation.parent_job_id == accepted_id
                        )
                    )
                )
            )
            <= 1
        )
    now[0] += timedelta(seconds=6)
    worker.tick()
    with sessions() as session:
        cleanup = session.scalar(select(Job).where(Job.kind == "recipe.stop"))
        assert cleanup is not None
        assert cleanup.id == accepted_id
        assert cleanup.payload["workload_intent_ordinal"] == ordinal
        assert cleanup.payload["owner_id"] == started.owner_id
        original = session.get(AgentOperation, fenced_operation(sessions, claim).id)
        assert original is not None
        assert original.state == "failed"
        assert _required(session.get(RecipeRun, started.owner_id)).state == "stopping"
        assert (
            session.scalar(
                select(ResourceReservation.state).where(
                    ResourceReservation.owner_kind == "run",
                    ResourceReservation.owner_id == started.owner_id,
                )
            )
            == "active"
        )
    # A lost worker response re-enters the same child instead of issuing a
    # second stop or advancing the workload intent.
    now[0] += timedelta(seconds=6)
    assert not worker.tick()
    with sessions() as session:
        assert (
            len(tuple(session.scalars(select(Job).where(Job.kind == "recipe.stop"))))
            == 1
        )
    stop = claim_agent(
        restarted_jobs,
        fenced_operation(sessions, claim).node_id,
        "serial-0",
    )
    assert stop is not None
    assert fenced_operation(sessions, stop).parent_job_id == cleanup.id
    restarted_jobs.record_result(
        _result(
            stop,
            {
                "status": "failed",
                "error_code": "runtime_observation_unavailable",
                "reason": "runtime temporarily unavailable",
                "failure_kind": "temporary-dependency",
            },
            state="failed",
        )
    )
    with sessions() as session:
        child = _required(
            session.get(AgentOperation, fenced_operation(sessions, stop).id)
        )
        assert _required(session.get(Job, cleanup.id)).state == "queued"
        assert child.next_action_at is not None
        now[0] = child.next_action_at + timedelta(seconds=1)
    retry = claim_agent(
        restarted_jobs,
        fenced_operation(sessions, claim).node_id,
        "serial-0",
    )
    assert retry is not None
    assert fenced_operation(sessions, retry).id == fenced_operation(sessions, stop).id
    assert fenced_attempt(sessions, retry).attempt == (
        fenced_attempt(sessions, stop).attempt + 1
    )
    restarted_jobs.record_result(_result(retry, {}))
    now[0] += timedelta(seconds=6)
    worker.tick()
    with sessions() as session:
        run = session.get(RecipeRun, started.owner_id)
        assert run is not None
        assert run.state == "stopped"
        assert (
            session.scalar(
                select(ResourceReservation.state).where(
                    ResourceReservation.owner_kind == "run",
                    ResourceReservation.owner_id == started.owner_id,
                )
            )
            == "released"
        )
        retired = session.get(Job, started.id)
        assert retired is not None
        assert _required(retired.result)["recovery"] == "retry creates a new operation"
        assert "exact cleanup confirmed" in (retired.status_reason or "")
        installation_id = run.installation_id

    def fresh(_):
        plan = restarted.preview_run(installation_id, "after-retirement")
        return restarted.start(
            plan,
            plan_digest=plan.plan_digest,
            actor="admin",
            request_id="after-retirement-start",
        )

    def assert_reason(receipt):
        assert _required(receipt.result).get("cancelled") is True

    assert_ended_without_blocking(
        SimpleNamespace(sessions=sessions),
        started,
        end=lambda _: retired,
        fresh=fresh,
        request_key=lambda receipt: receipt.id,
        assert_reason=assert_reason,
    )


@pytest.mark.usefixtures("damaged_json_rows")
def test_retirement_refuses_expired_lease_inside_issued_launch_budget(
    tmp_path: Path, postgres_engine
) -> None:
    sessions, _lifecycle, _jobs, projection, started, claim = _parked_start(
        tmp_path, postgres_engine
    )
    with sessions.begin() as session:
        operation = session.get(AgentOperation, fenced_operation(sessions, claim).id)
        assert operation is not None
        operation.payload = {
            **operation.payload,
            "start_deadline": (NOW + timedelta(minutes=1)).isoformat(),
        }
    assert projection.retire_job is not None
    with pytest.raises(OperatorRetirementRefused):
        projection.retire_job(started.id)
    with sessions() as session:
        assert _required(session.get(Job, started.id)).state == PARKED
        assert _required(session.get(RecipeRun, started.owner_id)).state == "starting"


def test_retirement_cleanup_never_takes_newer_workload_authority(
    tmp_path: Path, postgres_engine
) -> None:
    sessions, lifecycle, _jobs, projection, started, claim = _parked_start(
        tmp_path, postgres_engine
    )
    assert projection.retire_job is not None
    projection.retire_job(started.id)
    with sessions.begin() as session:
        node = session.get(AgentNode, fenced_operation(sessions, claim).node_id)
        assert node is not None
        node.workload_intent_ordinal += 1
        newer = node.workload_intent_ordinal
    lifecycle._clock = lambda: NOW + timedelta(seconds=6)
    assert not lifecycle.reconcile_retired_operations()
    with sessions() as session:
        assert session.scalar(select(Job.id).where(Job.kind == "recipe.stop")) is None
        assert (
            _required(
                session.get(AgentNode, fenced_operation(sessions, claim).node_id)
            ).workload_intent_ordinal
            == newer
        )
        assert "newer workload intent owns cleanup" in (
            _required(session.get(Job, started.id)).status_reason or ""
        )
        assert (
            session.scalar(
                select(ResourceReservation.state).where(
                    ResourceReservation.owner_kind == "run",
                    ResourceReservation.owner_id == started.owner_id,
                )
            )
            == "active"
        )


def test_retired_runs_cleanup_joins_the_newer_intent_once_the_run_ended(
    tmp_path: Path, postgres_engine
) -> None:
    """A run no newer load can take over is stopped under the intent its
    Sparks share now, without taking a newer one."""
    sessions, lifecycle, _jobs, projection, started, claim = _parked_start(
        tmp_path, postgres_engine
    )
    assert projection.retire_job is not None
    projection.retire_job(started.id)
    with sessions.begin() as session:
        node = _required(
            session.get(AgentNode, fenced_operation(sessions, claim).node_id)
        )
        node.workload_intent_ordinal += 1
        newer = node.workload_intent_ordinal
        _required(session.get(RecipeRun, started.owner_id)).state = "lost"
    lifecycle._clock = lambda: NOW + timedelta(seconds=6)
    assert lifecycle.reconcile_retired_operations()
    with sessions() as session:
        stop = _required(
            session.scalar(select(Job).where(Job.kind == "recipe.stop").limit(1))
        )
        assert stop.payload["workload_intent_ordinal"] == newer
        assert (
            _required(
                session.get(AgentNode, fenced_operation(sessions, claim).node_id)
            ).workload_intent_ordinal
            == newer
        )
        stop_id, nodes = stop.id, stop.targets
        installation_id = _required(
            session.get(RecipeRun, started.owner_id)
        ).installation_id
    for node in nodes:
        lifecycle.record_node_result(stop_id, node, succeeded=True, evidence={})
    plan = lifecycle.preview_run(installation_id, "after-retirement")
    fresh = lifecycle.start(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id="after-retired"
    )
    assert fresh.state in {LifecycleState.QUEUED, LifecycleState.RUNNING}


def test_retirement_keeps_a_stored_tail_whose_dropped_counts_are_null(
    tmp_path: Path, postgres_engine
) -> None:
    """The agent reports null counts for an announced-truncated tail; a result
    stored with them retires, and a fresh request is admitted afterwards."""
    sessions, lifecycle, _jobs, projection, started, claim = _parked_start(
        tmp_path, postgres_engine
    )
    node_id = fenced_operation(sessions, claim).node_id
    unknown = {
        "text": "Killed",
        "truncated": True,
        "dropped_bytes": None,
        "dropped_lines": None,
    }
    known = {**unknown, "text": "", "truncated": False}
    known["dropped_bytes"] = known["dropped_lines"] = 0
    failure = AgentFailureResult.model_validate(
        {
            "reason": "start failed",
            "diagnostics": {
                "schema_version": 1,
                "collected_at": NOW.isoformat(),
                "phase": "starting",
                "category": "runtime",
                "stdout": known,
                "stderr": unknown,
                "versions": [],
                "sandbox": [],
                "storage": [],
                "preflight": [],
                "collector_errors": [],
            },
        }
    )
    with sessions.begin() as session:
        _required(session.get(Job, started.id)).result = RecipeOperationResult(
            successful_nodes=[],
            failed_nodes=[node_id],
            node_evidence={node_id: failure},
        ).model_dump(mode="json")
    assert projection.retire_job is not None
    projection.retire_job(started.id)
    with sessions() as session:
        retired = _required(session.get(Job, started.id))
        assert retired.state == "failed"
        result = cast("dict[str, Any]", _required(retired.result))
        evidence = result["node_evidence"][node_id]
        assert evidence["diagnostics"]["stderr"]["dropped_bytes"] is None
    with sessions.begin() as session:
        _required(session.get(RecipeRun, started.owner_id)).state = "lost"
    lifecycle._clock = lambda: NOW + timedelta(seconds=6)
    assert lifecycle.reconcile_retired_operations()
    with sessions() as session:
        stop = _required(
            session.scalar(select(Job).where(Job.kind == "recipe.stop").limit(1))
        )
        stop_id, nodes = stop.id, stop.targets
        installation_id = _required(
            session.get(RecipeRun, started.owner_id)
        ).installation_id
    for node in nodes:
        lifecycle.record_node_result(stop_id, node, succeeded=True, evidence={})
    plan = lifecycle.preview_run(installation_id, "after-null-tail")
    fresh = lifecycle.start(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id="after-null-tail"
    )
    assert fresh.state in {LifecycleState.QUEUED, LifecycleState.RUNNING}


def test_retired_installation_cleanup_is_reissued_after_a_denial(
    tmp_path: Path, postgres_engine
) -> None:
    sessions, lifecycle, _queue, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    now = [NOW]
    jobs = AgentJobService(sessions, clock=lambda: now[0])
    lifecycle._clock = lambda: now[0]
    lifecycle._agent_jobs = jobs
    jobs.set_result_consumer(lifecycle.consume_agent_result)
    plan = lifecycle.preview_install(mapping_id, build_id)
    install = lifecycle.install(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id="retired-install"
    )
    claim = claim_agent(jobs, nodes[0], "serial-0")
    assert claim is not None
    with sessions.begin() as session:
        child = _required(
            session.get(AgentOperation, fenced_operation(sessions, claim).id)
        )
        child.state = PARKED
        child.current_attempt = RecoveryPolicy().max_failures
        attempt = _required(
            session.scalar(
                select(AgentOperationAttempt).where(
                    AgentOperationAttempt.operation_id == child.id,
                )
            )
        )
        attempt.attempt = child.current_attempt
        attempt.lease_deadline = NOW - timedelta(seconds=1)
        _required(session.get(Job, install.id)).state = PARKED
    projection = durable_operation_services(
        sessions,
        tmp_path / "routes",
        clock=lambda: now[0],
        cursors=TokenCodec(b"k" * 32).cursor_codec(),
    )
    assert projection.retire_job is not None
    projection.retire_job(install.id)
    now[0] += timedelta(seconds=6)
    progressed = lifecycle.reconcile_retired_operations()
    with sessions() as session:
        reason = _required(session.get(Job, install.id)).status_reason
    assert progressed, reason
    cleanup = claim_agent(jobs, nodes[0], "serial-0")
    assert cleanup is not None
    assert cleanup.operation == "recipe.uninstall"
    jobs.record_result(
        _result(
            cleanup,
            {
                "status": "failed",
                "error_code": "authority_revoked",
                "reason": "installation cleanup access denied",
                "failure_kind": "invalid-authority",
            },
            state="failed",
        )
    )
    # Neither the denial nor the time since the retirement (past the 660 s
    # window that once ended it) abandons the cleanup: it is issued again.
    now[0] += timedelta(seconds=700)
    assert lifecycle.reconcile_retired_operations()
    retry = claim_agent(jobs, nodes[0], "serial-0")
    assert retry is not None
    assert retry.operation == "recipe.uninstall"
    assert (
        fenced_operation(sessions, retry).id != fenced_operation(sessions, cleanup).id
    )
    with sessions() as session:
        assert (
            _required(session.get(RecipeInstallation, install.owner_id)).state
            != InstallationState.UNINSTALLED
        )
        child = _required(
            session.get(AgentOperation, fenced_operation(sessions, cleanup).id)
        )
        denied_attempt = _required(
            session.scalar(
                select(AgentOperationAttempt).where(
                    AgentOperationAttempt.operation_id == child.id,
                    AgentOperationAttempt.attempt == child.current_attempt,
                )
            )
        )
        denial = read_row_column(denied_attempt, "result")
        # The denial stays the first order's evidence.
        assert isinstance(denial, AgentFailureResult)
        assert denial.failure_kind == AgentFailureKind.INVALID_AUTHORITY
        # Uncertain physical space stays reserved until a receipt certifies it.
        assert (
            session.scalar(
                select(ResourceReservation.state).where(
                    ResourceReservation.owner_kind == "installation",
                    ResourceReservation.owner_id == install.owner_id,
                )
            )
            == ReservationState.ACTIVE
        )
        retirement = read_row_column(_required(session.get(Job, install.id)), "result")
        assert isinstance(retirement, RecipeOperationCancellationResult)
        assert retirement.recovery is None

    refresh_inventory(sessions, now[0])
    record_passing_preflight(sessions, now[0])
    fresh_plan = lifecycle.preview_install(mapping_id, build_id)
    fresh = lifecycle.install(
        fresh_plan,
        plan_digest=fresh_plan.plan_digest,
        actor="admin",
        request_id="after-denied-retirement",
    )
    assert fresh.id != install.id
    assert fresh.state in {LifecycleState.QUEUED, LifecycleState.RUNNING}


def test_retired_cleanup_that_is_busy_waits_instead_of_aborting_the_pass(
    tmp_path: Path, postgres_engine, monkeypatch
) -> None:
    sessions, lifecycle, _queue, mapping_id, build_id, nodes = setup_services(
        tmp_path, engine=postgres_engine
    )
    now = [NOW]
    jobs = AgentJobService(sessions, clock=lambda: now[0])
    lifecycle._clock = lambda: now[0]
    lifecycle._agent_jobs = jobs
    jobs.set_result_consumer(lifecycle.consume_agent_result)
    plan = lifecycle.preview_install(mapping_id, build_id)
    install = lifecycle.install(
        plan, plan_digest=plan.plan_digest, actor="admin", request_id="busy-install"
    )
    claim = claim_agent(jobs, nodes[0], "serial-0")
    assert claim is not None
    with sessions.begin() as session:
        child = _required(
            session.get(AgentOperation, fenced_operation(sessions, claim).id)
        )
        child.state = PARKED
        child.current_attempt = RecoveryPolicy().max_failures
        attempt = _required(
            session.scalar(
                select(AgentOperationAttempt).where(
                    AgentOperationAttempt.operation_id == child.id,
                )
            )
        )
        attempt.attempt = child.current_attempt
        attempt.lease_deadline = NOW - timedelta(seconds=1)
        _required(session.get(Job, install.id)).state = PARKED
    projection = durable_operation_services(
        sessions,
        tmp_path / "routes",
        clock=lambda: now[0],
        cursors=TokenCodec(b"k" * 32).cursor_codec(),
    )
    assert projection.retire_job is not None
    projection.retire_job(install.id)

    def busy(*_args, **_kwargs):
        raise RunAdmissionBusy("uninstall admission is busy")

    monkeypatch.setattr(lifecycle, "uninstall", busy)
    now[0] += timedelta(seconds=6)
    assert not lifecycle.reconcile_retired_operations()
    with sessions() as session:
        job = _required(session.get(Job, install.id))
        assert "next reconciliation at" in (job.status_reason or "")
        assert job.next_action_at is not None

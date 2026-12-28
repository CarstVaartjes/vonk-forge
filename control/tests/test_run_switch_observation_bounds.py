"""Bounded parent observation never turns missing evidence into a route effect."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from vonk_agent_protocol.agent_words import ProfileChildPhase
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_control.agent_operation_facts import START_STALL_WINDOW
from vonk_control.jobs.documents import (
    RecipeStartParent,
    RunSwitchJobPayload,
    controller_recipe_document,
)
from vonk_control.models.execution import RecipeRun, RunNode
from vonk_control.models.fleet import AgentCertificate
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.reservations.owners import release_dead_owner_reservations
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_contract.phase_results import RunSwitchFinalVerifyResult
from vonk_control.run_switch_contract.requests import (
    RunSwitchApplyRequest,
    RunSwitchStopApplyRequest,
)
from vonk_control.run_switch_operations.constants import (
    _FINAL_VERIFICATION_MAX_SECONDS,
)
from vonk_control.run_switch_operations.errors import (
    RunSwitchOperationConflict,
    RunSwitchRetryLater,
)
from vonk_control.run_switch_operations.interfaces import PhaseExecution
from vonk_control.run_switch_operations.observation_helpers import (
    _start_child_request_key,
)
from vonk_control.run_switch_operations.service import RunSwitchOperationService
from vonk_control.stored.rows import read_row_column

from .non_blocking import assert_ended_without_blocking
from .recipe_operations_support import NOW
from .run_switch_operations_support import (
    _child_operation_id,
    _ObservingLifecycle,
    _parked_start_switch,
    _request,
    _result,
)


def test_a_loading_start_publishes_the_deadline_the_controller_rules_by(tmp_path):
    """A client that trusts the published deadline gave up on a start that went on."""
    service, operation, _start_index = _parked_start_switch(tmp_path, healthy=False)
    sessions = service._sessions
    accepted = NOW + timedelta(minutes=30)
    progressed = NOW + timedelta(hours=2)
    with sessions.begin() as session:
        start = session.get_one(
            Job, _child_operation_id(service.get(operation.operation_id))
        )
        start.state = "running"
        parent = read_row_column(start, "payload")
        assert isinstance(parent, RecipeStartParent)
        document = controller_recipe_document(
            parent.model_copy(update={"start_deadline": accepted})
        )
        assert isinstance(document, dict)
        start.payload = {**document}
        # What the start's dispatch recorded.
        row = session.get_one(Job, operation.operation_id)
        row.result = {**(row.result or {}), "start_deadline": accepted.isoformat()}
        for order in session.scalars(
            select(AgentOperation).where(AgentOperation.parent_job_id == start.id)
        ):
            order.state, order.current_attempt = "running", 1
            session.add(
                AgentOperationAttempt(
                    operation_id=order.id,
                    attempt=1,
                    fence=str(uuid.uuid4()),
                    lease_deadline=progressed + timedelta(seconds=30),
                    agent_certificate_serial=session.scalar(
                        select(AgentCertificate.serial).where(
                            AgentCertificate.node_id == order.node_id
                        )
                    ),
                    state="running",
                    progress={
                        "phase": "rank-launch",
                        "completed_bytes": 0,
                        "total_bytes_known": False,
                        "members": [],
                        "last_progress_at": progressed.isoformat(),
                    },
                )
            )
    service._clock = lambda: progressed + timedelta(minutes=1)

    service.tick()

    published = service.get(operation.operation_id).progress.start_deadline
    assert published == progressed + START_STALL_WINDOW


def test_expired_observation_preserves_published_route_and_admits_new_operation(
    tmp_path,
):
    """Catches stale observation withdrawing a serving route and orphaning its parent."""
    service, operation, _start_index = _parked_start_switch(tmp_path, healthy=True)
    sessions = service._sessions
    with sessions.begin() as session:
        job = session.get(Job, operation.operation_id)
        assert job is not None
        parent = read_row_column(job, "payload")
        assert isinstance(parent, RunSwitchJobPayload)
        plan = parent.plan
        run = session.scalar(select(RecipeRun))
        assert run is not None
        run_id = run.id
        run.state = RunState.RUNNING
        run.route_state = RouteState.PUBLISHED
        run.route_error = None
        progress = read_row_column(job, "result")
        assert isinstance(progress, RunSwitchOperationResult)
        progress.phase_index = len(plan.phases) - 1
        progress.phase = plan.phases[-1].kind
        progress.subphase = None
        progress.child_operation_id = None
        progress.start_deadline = NOW - timedelta(seconds=1)
        progress.final_verify_started_at = (NOW - timedelta(seconds=901)).timestamp()
        job.result = progress.model_dump(mode="json")
        node_id = job.targets[0]

    class MissingObservation:
        def execute(self, plan, phase, **_kwargs):
            return PhaseExecution(
                waiting=True,
                result=RunSwitchFinalVerifyResult(
                    phase=phase.kind,
                    run_id=run_id,
                    final_verified=False,
                    state=RunState.RUNNING,
                    route_state=RouteState.PUBLISHED,
                    healthy=False,
                    ranks=[],
                ),
            )

    service._phase_executor = MissingObservation()
    service._clock = lambda: NOW

    def end(_receipt):
        assert service._advance(operation.operation_id)
        with sessions() as session:
            run = session.get(RecipeRun, run_id)
            assert run is not None
            assert run.state == RunState.RUNNING
            assert run.route_state == RouteState.PUBLISHED
            assert run.route_error is None
        return service.get(operation.operation_id)

    def typed_reason(receipt):
        assert _result(receipt).failure_code == RunSwitchCode.FINAL_VERIFICATION_TIMEOUT

    assert_ended_without_blocking(
        SimpleNamespace(sessions=sessions),
        operation,
        end=end,
        fresh=lambda _world: service.apply(
            RunSwitchApplyRequest(
                **_request(sessions, node_id).model_dump(),
                request_key=str(uuid.uuid4()),
            ),
            actor="admin",
        ),
        assert_reason=typed_reason,
        request_key=lambda receipt: receipt.request_key,
    )


def _pending_stop(tmp_path):

    service, _parent, _index = _parked_start_switch(tmp_path, healthy=True)
    with service._sessions.begin() as session:
        run = session.scalar(select(RecipeRun))
        assert run is not None
        run_id = run.id
        run.route_state = RouteState.PUBLISHED
    operation = service.apply_stop(
        RunSwitchStopApplyRequest(run_id=run_id, request_key=str(uuid.uuid4())),
        actor="admin",
    )
    return service, operation, run_id


def test_final_verification_conflict_retries_in_place_without_replanning(tmp_path):
    """Catches a final verification that cannot observe re-planning its work.

    A Stop has no Start, so only the phase itself tells the dispatcher this is
    final verification: an unobservable check is looked at again in place.
    """

    service, operation, _run_id = _pending_stop(tmp_path)
    sessions = service._sessions
    with sessions.begin() as session:
        job = session.get(Job, operation.operation_id)
        assert job is not None
        parent = read_row_column(job, "payload")
        assert isinstance(parent, RunSwitchJobPayload)
        progress = read_row_column(job, "result")
        assert isinstance(progress, RunSwitchOperationResult)
        final_verify = parent.plan.phases[-1]
        assert final_verify.kind == "final_verify"
        progress.phase_index = final_verify.index
        progress.phase = final_verify.kind
        progress.completed_phases = ["stop"]
        progress.child_operation_id = None
        job.result = progress.model_dump(mode="json")
        job.state = LifecycleState.RUNNING
        node_id = job.targets[0]

    class UnobservableVerification:
        def execute(self, plan, phase, **_kwargs):
            raise RunSwitchOperationConflict("route withdrawal is not observed yet")

    service._phase_executor = UnobservableVerification()
    service._clock = lambda: NOW
    assert service._advance(operation.operation_id)

    with sessions() as session:
        job = session.get(Job, operation.operation_id)
        assert job is not None
        progress = read_row_column(job, "result")
        assert isinstance(progress, RunSwitchOperationResult)
        assert job.state not in {LifecycleState.FAILED, LifecycleState.CANCELLED}
        assert progress.phase == "final_verify"
        assert progress.force_replan is False
    # Verifying again in place never blocks the newest request.
    fresh = service.apply(
        RunSwitchApplyRequest(
            **_request(sessions, node_id).model_dump(),
            request_key=str(uuid.uuid4()),
        ),
        actor="admin",
    )
    assert fresh.operation_id != operation.operation_id


def test_stop_apply_rejects_plan_digest_and_replays_by_request_key(tmp_path):
    """Catches a Stop accepting an ignored plan_digest or refusing a key replay."""

    service, parent, _index = _parked_start_switch(tmp_path, healthy=True)
    with service._sessions() as session:
        run = session.scalar(select(RecipeRun))
        assert run is not None
        run_id = run.id
        job = session.get(Job, parent.operation_id)
        assert job is not None
        node_id = job.targets[0]
    key = str(uuid.uuid4())

    with pytest.raises(ValidationError):
        RunSwitchStopApplyRequest.model_validate(
            {"run_id": run_id, "plan_digest": "a" * 64, "request_key": key}
        )

    def stop():
        return service.apply_stop(
            RunSwitchStopApplyRequest(run_id=run_id, request_key=key),
            actor="admin",
        )

    first = stop()
    assert stop().operation_id == first.operation_id
    # The newest request still wins after the Stop.
    fresh = service.apply(
        RunSwitchApplyRequest(
            **_request(service._sessions, node_id).model_dump(),
            request_key=str(uuid.uuid4()),
        ),
        actor="admin",
    )
    assert fresh.operation_id != first.operation_id


def test_unknown_stop_expires_across_restart_without_blocking_fresh_request(tmp_path):
    """Catches retryable observation exceptions escaping the stop's time bound."""

    service, operation, run_id = _pending_stop(tmp_path)
    sessions = service._sessions

    attempts = []

    class UnknownStop:
        def execute(self, plan, phase, **_kwargs):
            attempts.append(phase.kind)
            raise RunSwitchRetryLater(RunSwitchCode.STOP_VERIFICATION_PENDING)

    service._phase_executor = UnknownStop()
    service._clock = lambda: NOW
    assert service._advance(operation.operation_id)
    assert service.get(operation.operation_id).state == LifecycleState.RUNNING
    assert len(attempts) == 1
    # The persisted acceptance time is the bound: changing the cause or
    # restarting observation cannot buy another day of retrying the same clear.
    service = RunSwitchOperationService(
        sessions,
        lifecycle=service._lifecycle,
        artifacts=service._artifacts,
        phase_executor=UnknownStop(),
        memory_floor_bytes=0,
        clock=lambda: NOW + timedelta(seconds=_FINAL_VERIFICATION_MAX_SECONDS + 1),
    )

    def end(_receipt):
        assert service._advance(operation.operation_id)
        with sessions() as session:
            run = session.get(RecipeRun, run_id)
            assert run is not None
            assert run.route_state == RouteState.PUBLISHED
        return service.get(operation.operation_id)

    with sessions() as session:
        job = session.get(Job, operation.operation_id)
        assert job is not None
        node_id = job.targets[0]
    assert_ended_without_blocking(
        SimpleNamespace(sessions=sessions),
        operation,
        end=end,
        fresh=lambda _world: service.apply(
            RunSwitchApplyRequest(
                **_request(sessions, node_id).model_dump(),
                request_key=str(uuid.uuid4()),
            ),
            actor="admin",
        ),
        assert_reason=lambda receipt: _assert_code(
            receipt, RunSwitchCode.FINAL_VERIFICATION_TIMEOUT
        ),
        request_key=lambda receipt: receipt.request_key,
    )


def _assert_code(receipt, code):
    assert _result(receipt).failure_code == code


def test_disappeared_stop_target_ends_without_blocking_fresh_request(tmp_path):
    """Catches a missing exact run being retried forever as unknown bookkeeping."""
    service, operation, run_id = _pending_stop(tmp_path)
    sessions = service._sessions
    with sessions.begin() as session:
        run = session.get(RecipeRun, run_id)
        assert run is not None
        session.delete(run)
        job = session.get(Job, operation.operation_id)
        assert job is not None
        node_id = job.targets[0]

    def end(_receipt):
        assert service._advance(operation.operation_id)
        return service.get(operation.operation_id)

    assert_ended_without_blocking(
        SimpleNamespace(sessions=sessions),
        operation,
        end=end,
        fresh=lambda _world: service.apply(
            RunSwitchApplyRequest(
                **_request(sessions, node_id).model_dump(),
                request_key=str(uuid.uuid4()),
            ),
            actor="admin",
        ),
        assert_reason=lambda receipt: _assert_code(
            receipt, RunSwitchCode.STOP_TARGET_DISAPPEARED
        ),
        request_key=lambda receipt: receipt.request_key,
    )


def test_observed_stop_settles_lost_child_acknowledgement_and_admits_fresh(tmp_path):
    """Catches a parked stop child blocking even after its exact ranks stopped."""

    service, operation, run_id = _pending_stop(tmp_path)
    sessions = service._sessions
    lifecycle = service._lifecycle
    assert isinstance(lifecycle, _ObservingLifecycle)
    lifecycle._healthy = False
    assert operation.result is not None
    stop_plan = lifecycle.preview_stop(run_id)
    child = lifecycle.stop(
        run_id,
        plan_digest=stop_plan.plan_digest,
        actor="admin",
        request_id=str(uuid.uuid4()),
        workload_intent_ordinal=operation.result.workload_intent_ordinal,
    )
    with sessions.begin() as session:
        job = session.get(Job, operation.operation_id)
        assert job is not None
        parent = read_row_column(job, "payload")
        assert isinstance(parent, RunSwitchJobPayload)
        stop_index = next(
            phase.index
            for phase in parent.plan.phases
            if phase.kind == ProfileChildPhase.STOP
        )
        progress = read_row_column(job, "result")
        assert isinstance(progress, RunSwitchOperationResult)
        progress.phase_index = stop_index
        progress.phase = parent.plan.phases[stop_index].kind
        progress.child_operation_id = child.id
        progress.force_replan = False
        job.result = progress.model_dump(mode="json")
        job.state = LifecycleState.RUNNING
        parked = session.get(Job, child.id)
        assert parked is not None
        parked.state = LifecycleState.NEEDS_OPERATOR
        run = session.get(RecipeRun, run_id)
        assert run is not None
        run.state = RunState.STOPPED
        run.route_state = RouteState.WITHDRAWN
        for rank in session.scalars(select(RunNode).where(RunNode.run_id == run_id)):
            rank.state = RunState.STOPPED
        release_dead_owner_reservations(session, NOW)
        node_id = job.targets[0]

    def end(_receipt):
        for _ in range(4):
            service._advance(operation.operation_id)
        return service.get(operation.operation_id)

    ended, _fresh = assert_ended_without_blocking(
        SimpleNamespace(sessions=sessions),
        operation,
        end=end,
        fresh=lambda _world: service.apply(
            RunSwitchApplyRequest(
                **_request(sessions, node_id).model_dump(),
                request_key=str(uuid.uuid4()),
            ),
            actor="admin",
        ),
        assert_reason=lambda receipt: _assert_code(
            receipt, RunSwitchCode.FINAL_VERIFICATION_TIMEOUT
        ),
        request_key=lambda receipt: receipt.request_key,
    )
    assert ended.state == LifecycleState.SUCCEEDED


@pytest.mark.parametrize(
    "start_deadline",
    [None, NOW + timedelta(seconds=60)],
    ids=["single-spark", "two-phase"],
)
def test_verification_waits_while_its_start_is_live_then_a_window_after_it(
    tmp_path, start_deadline
):
    """Catches a model load cut at the 900 s verification cap while it still loads.

    A single-Spark start binds no start deadline; it once failed with
    FINAL_VERIFICATION_TIMEOUT 900 s after dispatch and its start was cancelled
    mid-load. The start is the live owner of the wait: verification waits for
    it however long it loads, and its window runs only from when it ended.
    """
    service, operation, _start_index = _parked_start_switch(tmp_path, healthy=False)
    sessions = service._sessions
    with sessions.begin() as session:
        job = session.get(Job, operation.operation_id)
        assert job is not None
        parent = read_row_column(job, "payload")
        assert isinstance(parent, RunSwitchJobPayload)
        plan = parent.plan
        progress = read_row_column(job, "result")
        assert isinstance(progress, RunSwitchOperationResult)
        assert progress.child_operation_id is not None
        start_id = progress.child_operation_id
        start = session.get(Job, start_id)
        assert start is not None
        run = session.scalar(select(RecipeRun))
        assert run is not None
        run_id = run.id
        node_id = job.targets[0]
        # The start this operation issued, still loading on its Spark.
        start.request_id = _start_child_request_key(operation.request_key)
        start.state = "running"
        progress.phase_index = len(plan.phases) - 1
        progress.phase = plan.phases[-1].kind
        progress.subphase = None
        progress.child_operation_id = None
        progress.start_deadline = start_deadline
        progress.final_verify_started_at = (NOW - timedelta(seconds=901)).timestamp()
        job.result = progress.model_dump(mode="json")

    class MissingObservation:
        def execute(self, plan, phase, **_kwargs):
            return PhaseExecution(
                waiting=True,
                result=RunSwitchFinalVerifyResult(
                    phase=phase.kind,
                    run_id=run_id,
                    final_verified=False,
                    state=RunState.STARTING,
                    route_state=RouteState.WITHDRAWN,
                    healthy=False,
                    ranks=[],
                ),
            )

    service._phase_executor = MissingObservation()
    now = [NOW + timedelta(hours=6)]
    service._clock = lambda: now[0]

    # Hours past the old 900 s cap and past any start budget: still waiting.
    service.tick()
    assert service.get(operation.operation_id).state not in {"failed", "cancelled"}
    with sessions.begin() as session:
        start = session.get(Job, start_id)
        assert start is not None
        assert start.state == "running"
        # The start's own stall ends it; the verification window starts here.
        start.state = "failed"
        start.updated_at = now[0]

    now[0] += timedelta(seconds=899)
    service.tick()
    assert service.get(operation.operation_id).state not in {"failed", "cancelled"}
    # The next observation (a minute's cadence) finds the window spent.
    now[0] += timedelta(seconds=61)

    def end(_receipt):
        service.tick()
        return service.get(operation.operation_id)

    def typed_reason(receipt):
        assert _result(receipt).failure_code == RunSwitchCode.FINAL_VERIFICATION_TIMEOUT

    assert_ended_without_blocking(
        SimpleNamespace(sessions=sessions),
        operation,
        end=end,
        fresh=lambda _world: service.apply(
            RunSwitchApplyRequest(
                **_request(sessions, node_id).model_dump(),
                request_key=str(uuid.uuid4()),
            ),
            actor="admin",
        ),
        assert_reason=typed_reason,
        request_key=lambda receipt: receipt.request_key,
    )

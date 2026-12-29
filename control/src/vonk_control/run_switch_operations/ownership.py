"""Ownership."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CursorResult, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from vonk_agent_protocol.agent_words import ProfileChildJobKind
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_control.jobs import states as job_states
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.recipe_builds.common import RecipeBuildAdmissionBusy
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_contract.plans import RunSwitchPlan
from vonk_control.run_switch_operations.contracts import ScopeIntentStatus
from vonk_control.run_switch_operations.errors import (
    RunSwitchRetryLater,
    _RunSwitchBuildParentChanged,
)
from vonk_control.run_switch_operations.observation_helpers import _phase_request_key
from vonk_control.run_switch_operations.planning_helpers import (
    _run_switch_payload,
    _scope_intent_status,
    _stored_job_plan,
)
from vonk_control.run_switch_operations.provider import _ADAPTER
from vonk_control.run_switch_operations.result_helpers import (
    _bound_workload_intent,
    _read_progress,
)
from vonk_control.run_switch_operations.results import _persisted_result
from vonk_control.stored.rows import read_row_column


def _lock_phase_owner(
    session: Session, request_key: str, phase_index: int, item_index: int
) -> Job | None:
    """Lock the RunSwitch whose phase ``request_key`` names, or return None.

    A phase runs under its operation's own request key or, after a retry or
    re-plan, under the current generation's ``_phase_request_key``. Both name
    the same owner; a key from an earlier generation names none. Only the
    matched row is locked (``NOWAIT``; the caller maps a busy lock and checks
    the owner's state and checkpoint itself).
    """

    def locked(condition: ColumnElement[bool]) -> Job | None:
        return session.scalar(
            select(Job)
            .where(condition)
            .with_for_update(nowait=True)
            .execution_options(populate_existing=True)
        )

    def current_key(job: Job) -> bool:
        generation = _read_progress(
            read_row_column(job, "result")
        ).phase_retry_generation
        return (
            type(generation) is int
            and generation > 0
            and request_key
            == _phase_request_key(job.request_id, phase_index, item_index, generation)
        )

    job = locked(Job.request_id == request_key)
    if job is not None:
        return job
    # A derived key cannot be inverted; only an active operation can own it.
    owner = next(
        (
            job
            for job in session.scalars(
                select(Job).where(
                    Job.kind == ProfileChildJobKind.RUN_SWITCH.value,
                    Job.state.in_(
                        job_states.words(
                            LifecycleState.QUEUED,
                            LifecycleState.RUNNING,
                            LifecycleState.OBSERVING,
                        )
                    ),
                )
            )
            if current_key(job)
        ),
        None,
    )
    job = locked(Job.id == owner.id) if owner is not None else None
    return job if job is not None and current_key(job) else None


def _complete_cancellation(
    job: Job, progress: RunSwitchOperationResult, now: datetime
) -> None:
    """End a cancelled operation: the child's phase ended (or none was issued).

    A cancellation record that cannot be read does not refuse the cancel: the
    operation still ends ``cancelled`` (rule 4), just without the requester's text.
    """

    _ADAPTER.cancelled(job, progress, now, reason=None)
    job.result = _persisted_result(progress)
    job.updated_at = now


def _fenced_job_update(
    session: Session,
    job: Job,
    values: dict[str, object],
    *,
    node_ids: tuple[str, ...] | None = None,
    ordinal: int | None = None,
) -> bool:
    """Update a locked RunSwitch Job only if its exact identity still matches.

    The conditions mirror what the caller just validated. A concurrent state,
    attempt, version or target-node change makes the statement update zero rows
    and the caller reports contention instead of overwriting newer ownership.
    """

    conditions: list[ColumnElement[bool]] = [
        Job.id == job.id,
        Job.kind == job.kind,
        Job.version == job.version,
        Job.state == job.state,
        Job.current_attempt == job.current_attempt,
        Job.request_id == job.request_id,
    ]
    if node_ids is not None:
        node_count = (
            select(func.count())
            .select_from(AgentNode)
            .where(
                AgentNode.node_id.in_(node_ids),
                AgentNode.state == NodeIdentityState.ACTIVE.value,
                AgentNode.revoked_at.is_(None),
                AgentNode.workload_intent_ordinal == ordinal,
            )
            .scalar_subquery()
        )
        conditions.append(node_count == len(node_ids))
    result = session.execute(
        update(Job)
        .where(*conditions)
        .values(**values, version=job.version + 1)
        .execution_options(synchronize_session=False)
    )
    return isinstance(result, CursorResult) and result.rowcount == 1


def _lock_current_build_parent(
    session: Session,
    *,
    plan: RunSwitchPlan,
    phase_index: int,
    item_index: int,
    actor: str,
    request_key: str,
    ordinal: int,
    child_id: object = None,
    cancellation: object = None,
) -> Job:
    """Fence build admission/observations with the same current parent intent.

    Read the target node snapshot, then lock only the parent row NOWAIT before
    the lifecycle service locks the build. Capacity admission updates node
    facts without conflicting with this transaction; the caller retains the
    parent lock through its SQL commit.
    """

    if not 0 <= phase_index < len(plan.phases) or (
        plan.phases[phase_index].kind,
        plan.phases[phase_index].subphase,
        plan.phases[phase_index].state,
    ) != ("prepare", "container-build", "planned"):
        raise RunSwitchRetryLater(
            RunSwitchCode.CONTAINER_BUILD_PLAN_INVALID, reason=WaitReason.STALE_PLAN
        )
    targets = {node.node_id for node in plan.spark_group.nodes}
    locked_nodes = targets | (
        {plan.build.builder_node_id} if plan.build.builder_node_id else set()
    )
    nodes = tuple(
        session.scalars(
            select(AgentNode)
            .where(AgentNode.node_id.in_(locked_nodes))
            .execution_options(populate_existing=True)
        )
    )
    try:
        job = _lock_phase_owner(session, request_key, phase_index, item_index)
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) != "55P03":
            raise
        raise RecipeBuildAdmissionBusy from error
    if (
        job is None
        or job.kind != ProfileChildJobKind.RUN_SWITCH.value
        or job.actor != actor
        or set(job.targets) != targets
        or len(nodes) != len(locked_nodes)
        or (payload := _run_switch_payload(job)) is None
        or payload.workload_intent_ordinal != ordinal
    ):
        raise RunSwitchRetryLater(
            RunSwitchCode.CONTAINER_BUILD_PARENT_INVALID,
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
    if _stored_job_plan(job) != plan:
        raise RunSwitchRetryLater(
            RunSwitchCode.CONTAINER_BUILD_PLAN_INVALID, reason=WaitReason.STALE_PLAN
        )
    current = _read_progress(read_row_column(job, "result"))
    if _bound_workload_intent(current) != ordinal:
        raise RunSwitchRetryLater(
            RunSwitchCode.CONTAINER_BUILD_PARENT_INVALID,
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
    if (
        not _checkpoint_matches(job, current, phase_index, item_index, child_id)
        or current.cancellation != cancellation
        or _scope_intent_status(session, job) != ScopeIntentStatus.CURRENT
    ):
        raise _RunSwitchBuildParentChanged(RunSwitchCode.CONTAINER_BUILD_PARENT_CHANGED)
    return job


def _checkpoint_matches(
    job: Job,
    progress: RunSwitchOperationResult,
    phase_index: int,
    item_index: int,
    child_id: object,
) -> bool:
    """Accept an out-of-transaction observation only for its original checkpoint."""
    return (
        job.state in {LifecycleState.QUEUED.value, LifecycleState.RUNNING.value}
        and progress.phase_index == phase_index
        and progress.item_index == item_index
        and progress.child_operation_id == child_id
    )

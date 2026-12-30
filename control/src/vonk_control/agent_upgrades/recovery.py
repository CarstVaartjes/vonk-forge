"""Agent upgrades: recovery."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, cast

from sqlalchemy import and_, or_, select, true
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.contracts import AgentResult
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control import agent_operation_states
from vonk_control.admission_locking import label_transaction
from vonk_control.agent_jobs.reconciler_writes import (
    current_attempt,
    guard_job,
    guard_operation,
    is_reconciler_conflict,
    limit_lock_wait,
)
from vonk_control.agent_jobs.retry import schedule_agent_upgrade_retry
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.agent_upgrade import KIND, UNSUPPORTED_DISPATCH
from vonk_control.lifecycle.types import CancelRequested, Outcome, Reported
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job, JobAttempt
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt

if TYPE_CHECKING:
    from vonk_control.agent_upgrades.service import AgentUpgradeService

from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_control.agent_upgrades.constants import _ACTIVE_ROLLOUT_STATES
from vonk_control.agent_upgrades.helpers import _aware, _failure_detail
from vonk_control.agent_upgrades.stored import _stored_package, _stored_result


class RecoveryMixin:
    def consume_agent_result(
        self,
        session: Session,
        operation: AgentOperation,
        attempt: AgentOperationAttempt,
        message: AgentResult,
    ) -> None:
        service = cast("AgentUpgradeService", self)
        if operation.kind != "agent.upgrade.v1":
            return
        parent = session.get(Job, operation.parent_job_id)
        if parent is None or parent.kind != KIND:
            return
        package = _stored_package(parent)
        if package is None:
            return
        # Read, never locked: this runs inside the agent's result contact.
        node = session.get(AgentNode, operation.node_id, populate_existing=True)
        if message.state == "succeeded" and (
            node is not None
            and service._contact_proves_target(node, operation, package, message)
        ):
            service._advance(session, parent)
            return
        if message.state not in {
            "succeeded",
            "failed",
            agent_operation_states.WIRE_UNKNOWN,
        }:
            return
        # A helper acknowledgement without exact fresh identity, and every
        # failure, is retried automatically behind the dpkg safety fence.  A
        # later authenticated contact that proves the target completes the
        # order first; the retry is dispatched only while the Spark still runs
        # the exact rollback source.  Meanwhile the rollout moves on.
        if (
            node is None
            or node.state != NodeIdentityState.ACTIVE
            or node.revoked_at is not None
        ):
            AgentOperationAdapter(session).settle(
                operation,
                attempt,
                parent,
                Reported.failed(
                    Disposition.FAIL,
                    reason="Spark is no longer an active enrolled node",
                ),
                service._clock(),
            )
        else:
            schedule_agent_upgrade_retry(operation, attempt, service._clock())
            detail = _failure_detail(attempt.result)
            if detail is not None:
                operation.status_reason = (f"{detail}; {operation.status_reason}")[:512]
        service._advance(session, parent)

    def heal_rollouts(self, limit: int = 8, requested_id: str | None = None) -> bool:
        """Heal legacy rollouts no order change will reach (a periodic tick).

        A live rollout, one the generic worker failed as an unsupported kind, and
        a ``running`` worker dispatch whose lease lapsed are projected from their
        orders again.
        A dispatch that still holds a live lease is left alone.  Bounded and
        idempotent: a row another transaction changed meanwhile is left to the
        next pass.  Returns whether anything changed.
        """
        service = cast("AgentUpgradeService", self)

        now = service._clock()
        with service._sessions() as session:
            candidates = list(
                session.execute(
                    select(Job.id, Job.targets)
                    .where(
                        Job.kind == "agent-upgrade",
                        Job.id == requested_id if requested_id is not None else true(),
                        or_(
                            Job.state.in_(job_states.LIVE),
                            and_(
                                Job.state == LifecycleState.FAILED,
                                Job.status_reason == UNSUPPORTED_DISPATCH,
                            ),
                        ),
                    )
                    .order_by(Job.updated_at, Job.id)
                    .limit(limit)
                )
            )
        healed = False
        for job_id, targets in candidates:
            try:
                with service._sessions.begin() as session:
                    label_transaction(session, "upgrade-redrive")
                    limit_lock_wait(session)
                    parent = session.get(Job, job_id)
                    if (
                        parent is None
                        or parent.targets != targets
                        or parent.kind != KIND
                    ):
                        continue
                    if parent.state == LifecycleState.FAILED:
                        if parent.status_reason != UNSUPPORTED_DISPATCH:
                            continue
                    elif parent.state not in _ACTIVE_ROLLOUT_STATES or (
                        parent.state == LifecycleState.RUNNING
                        and service._dispatch_is_live(session, parent, now)
                    ):
                        continue
                    if not guard_job(session, parent):
                        continue
                    parent = session.get(Job, job_id, populate_existing=True)
                    if (
                        parent is None
                        or parent.targets != targets
                        or parent.kind != KIND
                    ):
                        continue
                    before = (
                        parent.state,
                        parent.result,
                        tuple(
                            session.scalars(
                                select(AgentOperation.id)
                                .where(AgentOperation.parent_job_id == parent.id)
                                .order_by(AgentOperation.id)
                            )
                        ),
                    )
                    if parent.state == LifecycleState.FAILED:
                        if parent.status_reason != UNSUPPORTED_DISPATCH:
                            continue
                        service._rollouts.reopen(parent, now, reason=None)
                    elif parent.state not in _ACTIVE_ROLLOUT_STATES or (
                        parent.state == LifecycleState.RUNNING
                        and service._dispatch_is_live(session, parent, now)
                    ):
                        continue
                    service._advance(session, parent, lock_rows=False)
                    after = (
                        parent.state,
                        parent.result,
                        tuple(
                            session.scalars(
                                select(AgentOperation.id)
                                .where(AgentOperation.parent_job_id == parent.id)
                                .order_by(AgentOperation.id)
                            )
                        ),
                    )
                    healed = before != after or healed
            except Exception as error:
                if isinstance(error, StaleDataError) or is_reconciler_conflict(error):
                    continue
                raise
        if healed:
            service._operations.notify_available()
        return healed

    @staticmethod
    def _dispatch_is_live(session: Session, parent: Job, now: datetime) -> bool:
        attempt = (
            None
            if parent.current_attempt == 0
            else session.scalar(
                select(JobAttempt).where(
                    JobAttempt.job_id == parent.id,
                    JobAttempt.attempt == parent.current_attempt,
                )
            )
        )
        return (
            attempt is not None
            and attempt.state == LifecycleState.RUNNING
            and _aware(attempt.lease_deadline) > _aware(now)
        )

    def advance_node(self, node_id: str) -> None:
        """Resume every rollout that includes ``node_id`` when that Spark polls."""
        service = cast("AgentUpgradeService", self)

        now = service._clock()
        try:
            with service._sessions.begin() as session:
                limit_lock_wait(session)
                job_ids = [
                    job_id
                    for job_id, targets in session.execute(
                        select(Job.id, Job.targets).where(
                            Job.kind == "agent-upgrade",
                            Job.state.in_(_ACTIVE_ROLLOUT_STATES),
                        )
                    )
                    if isinstance(targets, list) and node_id in targets  # pyright: ignore[reportUnnecessaryIsInstance]  # stored JSON may not have the shape its column type names
                ]
                for job_id in job_ids:
                    parent = session.scalar(select(Job).where(Job.id == job_id))
                    if parent is None or parent.state not in _ACTIVE_ROLLOUT_STATES:
                        continue
                    service._settle_at_target(session, parent, node_id, now)
                    service._retry_parked(session, parent, now)
                    service._advance(session, parent)
        except (StaleDataError, OperationalError) as error:
            if isinstance(error, StaleDataError) or is_reconciler_conflict(error):
                return
            raise

    def _settle_at_target(
        self, session: Session, parent: Job, node_id: str, now: datetime
    ) -> None:
        """Resolve an attempted upgrade whose Spark reports the target build.

        Authenticated contact is the authority on what runs.  An install that
        was attempted and then reported a failure, or that expired, is
        converged by that identity alone; it never waits for a retry, a
        rollback receipt, or an operator.
        """
        service = cast("AgentUpgradeService", self)

        package = _stored_package(parent)
        if package is None:
            return
        node = session.get(AgentNode, node_id)
        if node is None or not service._at_target(node, package):
            return
        operations = list(
            session.scalars(
                select(AgentOperation)
                .where(
                    AgentOperation.parent_job_id == parent.id,
                    AgentOperation.node_id == node_id,
                    AgentOperation.state.in_(agent_operation_states.PARKED),
                    AgentOperation.current_attempt >= 1,
                )
                .execution_options(populate_existing=True)
            )
        )
        for operation in operations:
            attempt = current_attempt(session, operation, refresh=True)
            if not guard_operation(session, operation, attempt):
                continue
            session.refresh(operation)
            if attempt is not None:
                session.refresh(attempt)
            AgentOperationAdapter(session).settle(
                operation,
                attempt,
                parent,
                Reported(
                    Outcome.DONE,
                    reason="Spark reports it already runs the requested agent build",
                ),
                now,
            )

    def _retry_parked(self, session: Session, parent: Job, now: datetime) -> None:
        """Turn a parked order into an automatic, fenced retry."""

        operations = list(
            session.scalars(
                select(AgentOperation)
                .where(
                    AgentOperation.parent_job_id == parent.id,
                    AgentOperation.state.in_(agent_operation_states.PARKED),
                    AgentOperation.next_action_at.is_(None),
                )
                .execution_options(populate_existing=True)
            )
        )
        for operation in operations:
            attempt = current_attempt(session, operation, refresh=True)
            if not guard_operation(session, operation, attempt):
                continue
            session.refresh(operation)
            if attempt is not None:
                session.refresh(attempt)
            if operation.next_action_at is not None:
                continue
            node = session.get(AgentNode, operation.node_id)
            if (
                node is None
                or node.state != NodeIdentityState.ACTIVE
                or node.revoked_at is not None
            ):
                AgentOperationAdapter(session).settle(
                    operation,
                    attempt,
                    parent,
                    Reported.failed(
                        Disposition.FAIL,
                        reason="Spark is no longer an active enrolled node",
                    ),
                    now,
                )
                continue
            schedule_agent_upgrade_retry(operation, attempt, now)

    def _supersede_older(self, session: Session, job: Job, now: datetime) -> None:
        """The latest fleet upgrade request leads; older rollouts stop advancing.

        An older order already running on a Spark finishes under its own fence;
        queued and retry-parked orders are withdrawn so they cannot compete with
        the new request for the same Spark.
        """
        service = cast("AgentUpgradeService", self)
        limit_lock_wait(session)

        for older in session.scalars(
            select(Job).where(
                Job.kind == "agent-upgrade",
                Job.state.in_(_ACTIVE_ROLLOUT_STATES),
                Job.id != job.id,
            )
        ):
            older.result = (
                _stored_result(older)
                .model_copy(update={"superseded_by": job.id})
                .model_dump(mode="json", exclude_none=True)
            )
            older.version += 1
            operations = list(
                session.scalars(
                    select(AgentOperation)
                    .where(
                        AgentOperation.parent_job_id == older.id,
                        AgentOperation.state.in_(
                            agent_operation_states.QUEUED_OR_PARKED
                        ),
                    )
                    .execution_options(populate_existing=True)
                )
            )
            for operation in operations:
                attempt = current_attempt(session, operation, refresh=True)
                if not guard_operation(session, operation, attempt):
                    raise StaleDataError("agent upgrade operation changed concurrently")
                session.refresh(operation)
                if attempt is not None:
                    session.refresh(attempt)
                AgentOperationAdapter(session).settle(
                    operation,
                    attempt,
                    older,
                    CancelRequested(reason=f"superseded by agent upgrade {job.id}"),
                    now,
                )
            service._advance(session, older)

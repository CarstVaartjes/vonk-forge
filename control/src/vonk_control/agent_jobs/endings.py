"""Non-blocking endings retain uncertain effects without retaining queue ownership."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_control.agent_jobs.retirement import release_owned_reservations_in_session
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.types import CancelRequested
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.models.operations import AgentOperationAttempt

if TYPE_CHECKING:
    from vonk_control.agent_jobs.service import AgentJobService


def end_unobserved_order(
    service: AgentJobService,
    session: Session,
    operation: StoredOperation,
    attempt: AgentOperationAttempt | None,
    parent: Job | None,
    now: datetime,
    *,
    reason: WaitReason,
    note: str,
    lock_parent: bool = True,
) -> None:
    """End obsolete authority, never assert that an unobserved remote effect stopped.

    The exact historical fence and receipt remain available for reconciliation.
    The terminal queue row and lapsed attempt cannot own another launch, and a
    terminal parent releases its bookkeeping reservations. No route is changed.
    """
    adapter = AgentOperationAdapter(session)
    if attempt is not None:
        adapter.expire_attempt(attempt)
    adapter.settle(
        operation,
        attempt,
        parent,
        CancelRequested(reason=f"{reason.value}: {note}; remote effect unobserved"),
        now,
    )
    if parent is not None:
        service._aggregate_parent(session, parent.id, lock_parent=lock_parent)
        if parent.state in {
            LifecycleState.CANCELLED,
            LifecycleState.FAILED,
            LifecycleState.SUCCEEDED,
            LifecycleState.SUPERSEDED,
        }:
            release_owned_reservations_in_session(session, "job", parent.id, now)

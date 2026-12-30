"""Orchestration for the node-scoped agent queue."""

from __future__ import annotations

import hashlib
import uuid
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation
from vonk_agent_protocol.contracts import AgentClaim, canonical_payload
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason, WaitReason
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_control.agent_jobs.contracts import (
    _CONTROL_OPERATIONS,
    _RECIPE_CAPABILITIES,
    _TERMINAL_PARENT_STATES,
)
from vonk_control.agent_jobs.predicates import _document
from vonk_control.agent_jobs.stored import column_field, column_value
from vonk_control.agent_jobs.waits import record_queue_waits
from vonk_control.agent_operation_facts import _WORKLOAD_INTENT_OPERATIONS
from vonk_control.categorized_errors import InvalidValue, MissingRecord
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.node_capacity import node_capacity_admission
from vonk_control.optimistic import Stale, transition
from vonk_control.own_cleanup import CLEANUP_KINDS

if TYPE_CHECKING:
    from vonk_control.agent_jobs.service import AgentJobService

_JSON_OBJECT: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])


def enqueue(
    self: AgentJobService,
    parent_job_id: str,
    node_id: str,
    operation: str,
    authority_revision: str,
    payload: object,
) -> StoredOperation:
    def decide(session: Session) -> StoredOperation:
        return self.enqueue_in_session(
            session,
            parent_job_id,
            node_id,
            operation,
            authority_revision,
            payload,
            operation_id=str(uuid.uuid4()),
        )

    outcome = transition(self._sessions, decide)
    if isinstance(outcome, Stale):
        raise UnknownOutcomeError(
            "Parent job changed; retry the enqueue",
            reason=WaitReason.SCOPE_CHANGED,
        )
    stored = outcome.value
    self.notify_available()
    return stored


def enqueue_in_session(
    self: AgentJobService,
    session: Session,
    parent_job_id: str,
    node_id: str,
    operation: str,
    authority_revision: str,
    payload: object,
    *,
    operation_id: str,
    lock_rows: bool = True,
) -> StoredOperation:
    """Attach a caller-identified operation to the caller's transaction."""
    self._mark_started()
    now = self._clock()
    try:
        protocol_operation = AgentOperation(operation)
    except ValueError as error:
        raise InvalidValue(
            "agent operation is not supported by the control plane",
            reason=InvalidRequestReason.UNSUPPORTED,
        ) from error
    if protocol_operation.value not in _CONTROL_OPERATIONS:
        raise InvalidValue(
            "agent operation is not supported by the control plane",
            reason=InvalidRequestReason.UNSUPPORTED,
        )
    parent_hint = session.get(Job, parent_job_id)
    if parent_hint is None:
        raise MissingRecord(parent_job_id, reason=InvalidRequestReason.NOT_FOUND)
    scope = self._target_scope(column_value(parent_hint, "targets"))
    if scope is None or node_id not in scope:
        raise InvalidValue(
            "agent operation node must be a parent target",
            reason=InvalidRequestReason.CONFLICT,
        )
    uses_workload_admission = protocol_operation.value in _RECIPE_CAPABILITIES
    # Workload admission serializes overlapping scopes through per-node
    # ``node_capacity`` CAS; a mismatch raises ``AdmissionLockBusy``.
    scope_guard = (
        node_capacity_admission(session, scope, holder="agent-job")
        if uses_workload_admission and lock_rows
        else nullcontext()
    )
    with scope_guard:
        scopes_locked = self._lock_target_scopes(
            session,
            {"enqueue": (parent_job_id, scope)},
            node_id,
            nowait=uses_workload_admission,
            lock_rows=lock_rows,
        )
        if not scopes_locked:
            raise InvalidValue(
                "agent operation parent target scope changed",
                reason=InvalidRequestReason.SUPERSEDED,
            )
        node = session.scalar(select(AgentNode).where(AgentNode.node_id == node_id))
        if node is None:
            raise MissingRecord(node_id, reason=InvalidRequestReason.NOT_FOUND)
        if node.state != NodeIdentityState.ACTIVE or node.revoked_at is not None:
            raise InvalidValue(
                "agent operation node must be active",
                reason=InvalidRequestReason.NOT_READY,
            )
        parent = session.scalar(select(Job).where(Job.id == parent_job_id))
        if parent is None:
            raise MissingRecord(parent_job_id, reason=InvalidRequestReason.NOT_FOUND)
        if parent.state in _TERMINAL_PARENT_STATES:
            raise InvalidValue(
                "cannot enqueue an agent operation beneath a terminal parent",
                reason=InvalidRequestReason.NOT_READY,
            )
        if parent.authority_revision != authority_revision:
            raise InvalidValue(
                "agent operation authority revision must match its parent",
                reason=InvalidRequestReason.SUPERSEDED,
            )
        if node_id not in column_value(parent, "targets"):
            raise InvalidValue(
                "agent operation node must be a parent target",
                reason=InvalidRequestReason.CONFLICT,
            )
        workload_intent_ordinal = (
            column_field(parent, "payload", "workload_intent_ordinal")
            if operation in _WORKLOAD_INTENT_OPERATIONS
            else None
        )
        if operation in _WORKLOAD_INTENT_OPERATIONS and workload_intent_ordinal is None:
            raise InvalidValue(
                "workload operation requires a bound intent",
                reason=InvalidRequestReason.INCOMPLETE,
            )
        if workload_intent_ordinal is not None and (
            type(workload_intent_ordinal) is not int
            or workload_intent_ordinal < 1
            # A cleanup order keeps the intent its parent was admitted under.
            or (
                workload_intent_ordinal != node.workload_intent_ordinal
                and operation not in CLEANUP_KINDS
            )
        ):
            raise InvalidValue(
                "agent operation workload intent was superseded",
                reason=InvalidRequestReason.SUPERSEDED,
            )
        # The parent's aggregate depends on its orders; bump its version so a
        # concurrent parent aggregate is fenced and re-plans to include this one.
        parent.updated_at = now
        parent.version += 1
        reserved_fence = str(uuid.uuid4())
        payload_bytes = canonical_payload(protocol_operation, payload)
        final_payload = _JSON_OBJECT.validate_json(payload_bytes)
        validated = AgentClaim.model_validate(
            {
                "fence": reserved_fence,
                "operation": protocol_operation,
                "payload": final_payload,
                "deadline": now,
            }
        )
        stored = AgentOperationAdapter.new_order(
            id=operation_id,
            parent_job_id=parent_job_id,
            node_id=node_id,
            kind=protocol_operation.value,
            payload_digest=hashlib.sha256(payload_bytes).hexdigest(),
            payload=_document(validated.payload),
            authority_revision=authority_revision,
            workload_intent_ordinal=workload_intent_ordinal,
            current_attempt=0,
            created_at=now,
            updated_at=now,
        )
        session.add(stored)

        record_queue_waits(session, [stored], now)
        session.flush()
        return stored


def notify_available(self: AgentJobService) -> None:
    """Wake long polls after a caller-managed enqueue transaction commits."""
    with self._available:
        self._available.notify_all()

"""Results for the node-scoped agent queue."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_operations import AgentOperation
from vonk_agent_protocol.contracts import (
    AgentResult,
    AgentResultPayload,
    validate_result_for_operation,
)
from vonk_agent_protocol.lifecycle_vocabulary import (
    AgentResultState,
    FailureCode,
    InvalidRequestReason,
    LifecycleState,
    SecurityRefusalReason,
    WaitReason,
)
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.recipe_jobs import RecipeJobRunResult
from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control import agent_operation_states
from vonk_control.admission_locking import admission_attempts
from vonk_control.agent_contacts import record_contact
from vonk_control.agent_jobs.contracts import (
    _ABANDONABLE_OPERATIONS,
    _ENDED_PARENT_STATES,
    AgentFence,
    StaleAgentFence,
    StaleAgentRequest,
    cancelled_job_run,
)
from vonk_control.agent_jobs.evidence import (
    _failure_result,
    _lease_expiry_reason,
    sanitized_failure_report,
)
from vonk_control.agent_jobs.observation_receipts import adopt_observation_receipt
from vonk_control.agent_jobs.predicates import _document
from vonk_control.agent_jobs.retry import superseded_cancellation_deadline
from vonk_control.agent_jobs.stored import (
    column_field,
    column_is_document,
    column_message,
    column_value,
)
from vonk_control.agent_operation_facts import (
    _WORKLOAD_INTENT_OPERATIONS,
    fencing_intent,
)
from vonk_control.agent_operation_facts import aware as _aware
from vonk_control.agent_outcome import stored_report
from vonk_control.auth import AgentSource
from vonk_control.conditional_update import conditional_update
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.types import CancelRequested, LeaseLapsed, Outcome, Reported
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.models.operations import AgentOperationAttempt
from vonk_control.offline_stops import is_deferred_stop
from vonk_control.optimistic import Stale, transition
from vonk_control.own_cleanup import CLEANUP_KINDS

if TYPE_CHECKING:
    from vonk_control.agent_jobs.service import AgentJobService


def succeed(
    self: AgentJobService, fence: AgentFence, result: AgentResultPayload
) -> None:
    refused: UnknownOutcomeError | None = None
    for _attempt in admission_attempts():
        try:
            self._finish(fence, "succeeded", result=result, reason=None)
            return
        except UnknownOutcomeError as error:
            if error.typed_reason == WaitReason.SCOPE_CHANGED:
                raise
            refused = error
    assert refused is not None
    raise refused


def fail(
    self: AgentJobService,
    fence: AgentFence,
    reason: str,
    *,
    source: AgentSource | None = None,
) -> None:
    """Settle the attempt failed with an invalid-contract failure: not retried."""
    result = _failure_result(
        FailureCode.OPERATION_FAILED.value, reason, uncertain=False
    )
    refused: UnknownOutcomeError | None = None
    for _attempt in admission_attempts():
        try:
            self._finish(
                fence,
                AgentResultState.FAILED,
                result=result,
                reason=None,
                source=source,
            )
            return
        except UnknownOutcomeError as error:
            if error.typed_reason == WaitReason.SCOPE_CHANGED:
                raise
            refused = error
    assert refused is not None
    raise refused


def record_result(
    self: AgentJobService, message: AgentResult, *, source: AgentSource | None = None
) -> None:
    """Persist one exact agent result and consume it in the same transaction."""
    self._finish(
        message,
        message.state,
        result=message.result,
        reason=None,
        source=source,
    )


def record_late_result(
    self: AgentJobService, message: AgentResult, *, source: AgentSource | None = None
) -> bool:
    """Retain stale effects and reconcile exact completed output custody.

    Only the authenticated node may submit the exact historical fence.
    Certificate rotation may change its current TLS credential while the
    durable receipt still names the original certificate. An exact current
    transfer receipt settles its effect; other historical success and failure
    stay diagnostic. A typed cancellation acknowledgement may
    retire only the exact superseded order after the agent confirms its
    host action has ceased; it never applies that order's desired effect.
    """
    self._mark_started()

    def decide(session: Session, message: AgentResult = message) -> bool:
        hint = session.execute(
            select(
                StoredOperation.id,
                StoredOperation.node_id,
                AgentOperationAttempt.agent_certificate_serial,
                StoredOperation.parent_job_id,
            )
            .join(
                AgentOperationAttempt,
                AgentOperationAttempt.operation_id == StoredOperation.id,
            )
            .where(AgentOperationAttempt.fence == message.fence)
        ).one_or_none()
        if hint is None:
            raise StaleAgentFence(
                "agent operation lease, certificate, or fence is stale",
                reason=SecurityRefusalReason.STALE_FENCE,
            )
        operation_id, node_id, serial, parent_job_id = hint
        scopes = self._lock_operation_scopes(session, (operation_id,), node_id)
        if scopes is None or scopes[operation_id][0] != parent_job_id:
            raise StaleAgentFence(
                "agent operation authority is stale",
                reason=SecurityRefusalReason.STALE_FENCE,
            )
        # Certificate rotation replaces the TLS identity while retaining
        # the node's durable ledger. Authenticate current contact under
        # its fresh certificate; the expired attempt remains bound to the
        # original serial and fence for diagnostics only.
        contact_serial = (
            source.identity.certificate_serial if source is not None else serial
        )
        identity = self._lock_identity(session, node_id, contact_serial)
        now = self._clock()
        if identity is None or not self._identity_is_active(*identity, now):
            raise StaleAgentFence(
                "agent certificate is no longer active",
                reason=SecurityRefusalReason.STALE_FENCE,
            )
        node, certificate = identity
        self._verify_contact_source(source, node, certificate)
        if source is not None:
            # A late result proves the address, never a renewed contact.
            record_contact(
                session,
                node.node_id,
                contact_certificate_serial=certificate.serial,
                management_address=source.management_address,
                management_observed_at=_aware(now),
            )
        parent = session.get(Job, parent_job_id)
        operation = session.get(StoredOperation, operation_id, populate_existing=True)
        attempt = session.scalar(
            select(AgentOperationAttempt)
            .where(AgentOperationAttempt.fence == message.fence)
            .execution_options(populate_existing=True)
        )
        if operation is not None and attempt is not None:
            op_ok = conditional_update(
                session,
                update(StoredOperation)
                .where(
                    StoredOperation.id == operation.id,
                    StoredOperation.state == operation.state,
                    StoredOperation.current_attempt == operation.current_attempt,
                    StoredOperation.authority_revision == operation.authority_revision,
                )
                .values(state=StoredOperation.state),
            )
            attempt_ok = op_ok and conditional_update(
                session,
                update(AgentOperationAttempt)
                .where(
                    AgentOperationAttempt.id == attempt.id,
                    AgentOperationAttempt.operation_id == operation.id,
                    AgentOperationAttempt.attempt == attempt.attempt,
                    AgentOperationAttempt.fence == message.fence,
                    AgentOperationAttempt.state == attempt.state,
                )
                .values(state=AgentOperationAttempt.state),
            )
            if not attempt_ok:
                raise StaleDataError("agent operation or attempt changed concurrently")
            operation = session.get(
                StoredOperation, operation_id, populate_existing=True
            )
            attempt = session.get(
                AgentOperationAttempt, attempt.id, populate_existing=True
            )
        if (
            parent is None
            or operation is None
            or attempt is None
            or node.state != NodeIdentityState.ACTIVE
            or node.revoked_at is not None
            or self._target_scope(column_value(parent, "targets"))
            != scopes[operation_id][1]
            or operation.authority_revision != parent.authority_revision
            or attempt.operation_id != operation.id
            or attempt.agent_certificate_serial != serial
        ):
            raise StaleAgentFence(
                "agent operation authority or expired attempt is stale",
                reason=SecurityRefusalReason.STALE_FENCE,
            )
        # A child receipt must be fenced even when parent state is unchanged.
        parent.version += 1
        message, _outcome = stored_report(operation.kind, message)
        validate_result_for_operation(
            operation.kind, message.result, state=message.state
        )
        if message.state in agent_operation_states.FAILURE_REPORT:
            message = sanitized_failure_report(operation.kind, message)
        evidence = _document(message.result)
        if agent_operation_states.attempt_wire_state(
            attempt
        ) == message.state and column_message(attempt, "result") == canonical_message(
            evidence
        ):
            return False
        superseded_intent = operation.kind not in CLEANUP_KINDS and fencing_intent(
            operation
        ) not in {None, node.workload_intent_ordinal}
        if adopt_observation_receipt(
            self,
            session,
            operation,
            attempt,
            parent,
            node,
            message.result,
            now,
            state=message.state,
        ):
            return True
        if (
            message.state == "cancelled"
            and (
                (
                    superseded_intent
                    and operation.kind in _WORKLOAD_INTENT_OPERATIONS
                    and operation.workload_intent_ordinal
                    == column_field(parent, "payload", "workload_intent_ordinal")
                )
                or cancelled_job_run(operation, parent)
            )
            and column_is_document(parent, "result")
            and superseded_cancellation_deadline(column_value(parent, "result"))
            is not None
            and operation.current_attempt == attempt.attempt
            and operation.state in agent_operation_states.RUNNING_OR_PARKED
            and (
                attempt.state == LifecycleState.RUNNING
                or agent_operation_states.attempt_lapsed(attempt)
            )
            and column_value(attempt, "result") is None
            and (
                (
                    operation.kind == AgentOperation.RECIPE_JOB_RUN.value
                    and isinstance(message.result, RecipeJobRunResult)
                    and message.result.exit_code == 130
                    and not message.result.outputs
                )
                or (
                    operation.kind != AgentOperation.RECIPE_JOB_RUN.value
                    and evidence.get("error_code")
                    == FailureCode.OPERATION_CANCELLED.value
                    and evidence.get("uncertain") is not True
                )
            )
        ):
            adapter = AgentOperationAdapter(session)
            adapter.record_report(attempt, "cancelled", message.result)
            # The agent confirmed its host action has ceased: a definite end.
            adapter.settle(
                operation,
                attempt,
                parent,
                Reported(Outcome.CANCELLED, reason="cancellation confirmed"),
                now,
            )
            if self._result_consumer is not None:
                self._result_consumer(session, operation, attempt, message)
            self._aggregate_parent(session, operation.parent_job_id)
            return True
        if attempt.state == LifecycleState.RUNNING and (
            _aware(attempt.lease_deadline) <= _aware(now) or superseded_intent
        ):
            AgentOperationAdapter.expire_attempt(attempt)
            if (
                operation.current_attempt == attempt.attempt
                and operation.state == LifecycleState.RUNNING
            ):
                lapse_reason = _lease_expiry_reason(operation, attempt, node, now)
                adapter = AgentOperationAdapter(session)
                if parent.state in _ENDED_PARENT_STATES and not is_deferred_stop(
                    parent, operation
                ):
                    # The job already ended, so nothing can claim or resume
                    # this order: it ends with it instead of waiting.
                    adapter.settle(
                        operation,
                        attempt,
                        parent,
                        CancelRequested(
                            reason=(
                                f"job {parent.id} ended without this operation; "
                                "its retry was abandoned"
                                if operation.kind in _ABANDONABLE_OPERATIONS
                                else f"{lapse_reason}; its job already ended"
                            )
                        ),
                        now,
                    )
                else:
                    # An interrupted exact-resume order reconciles its own
                    # effect on the next attempt: the core schedules it here,
                    # as the claim and sweep paths do, instead of waiting
                    # for an operator.
                    adapter.settle(
                        operation,
                        attempt,
                        parent,
                        LeaseLapsed(reason=lapse_reason),
                        now,
                    )
                if parent.state in job_states.IN_FLIGHT:
                    self._aggregate_parent(session, operation.parent_job_id)
        if attempt.state == LifecycleState.RUNNING:
            # Its lease still runs, so this result is early, not superseded: a
            # 409 would make the agent drop the only copy of its evidence.
            raise UnknownOutcomeError(
                "the attempt has not lapsed yet; send this result again",
                reason=WaitReason.REPORT_UNCERTAIN,
            )
        if not agent_operation_states.attempt_lapsed(attempt):
            raise StaleAgentRequest(
                "agent operation attempt is not expired",
                reason=InvalidRequestReason.NOT_READY,
            )
        if column_value(attempt, "result") is not None:
            if column_message(attempt, "result") != canonical_message(evidence):
                raise StaleAgentRequest(
                    "expired attempt evidence changed",
                    reason=InvalidRequestReason.CONFLICT,
                )
            return True
        attempt.result = evidence
        return True

    outcome = transition(self._sessions, decide)
    if isinstance(outcome, Stale):
        raise UnknownOutcomeError(
            "Job result is contended; reconcile again on the next tick",
            reason=WaitReason.SCOPE_CHANGED,
        )
    return outcome.value

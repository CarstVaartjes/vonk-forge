"""Identity for the node-scoped agent queue."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from vonk_agent_protocol.claims import AGENT_PROTOCOL_VERSION, AgentRuntimeIdentity
from vonk_agent_protocol.contracts import AgentClaim, AgentProgress, AgentResult
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    SecurityRefusalReason,
)
from vonk_agent_protocol.state_machines import CertificateRecordState, NodeIdentityState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.agent_contacts import record_contact
from vonk_control.agent_jobs.contracts import (
    AgentContactIdentityMismatch,
    AgentFence,
    StaleAgentFence,
)
from vonk_control.agent_jobs.stored import (
    column_field,
    column_is_document,
    column_value,
)
from vonk_control.agent_operation_facts import (
    _WORKLOAD_INTENT_OPERATIONS,
    fencing_intent,
)
from vonk_control.agent_operation_facts import aware as _aware
from vonk_control.agent_operation_facts import (
    lapsed_renewal_allowed as _lapsed_renewal_allowed,
)
from vonk_control.auth import AgentSource
from vonk_control.cancelled_runtime import cancellation_stop_current
from vonk_control.categorized_errors import InvalidValue
from vonk_control.inventory.items import record_runtime
from vonk_control.jobs import states as job_states
from vonk_control.logging import redact_text
from vonk_control.models.fleet import AgentCertificate, AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.models.operations import AgentOperationAttempt
from vonk_control.offline_stops import is_deferred_stop
from vonk_control.own_cleanup import CLEANUP_KINDS

if TYPE_CHECKING:
    from vonk_control.agent_jobs.service import AgentJobService


def _active(
    self: AgentJobService,
    session: Session,
    fence: AgentFence,
    *,
    source: AgentSource | None = None,
    allow_superseded_cancellation: bool = False,
    allow_lapsed_renewal: bool = False,
) -> tuple[StoredOperation, AgentOperationAttempt]:

    token = self._fence_token(fence)
    identity_hint = session.execute(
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
        .where(AgentOperationAttempt.fence == token)
    ).one_or_none()
    if identity_hint is None:
        raise StaleAgentFence(
            "agent operation lease, certificate, or fence is stale",
            reason=SecurityRefusalReason.STALE_FENCE,
        )
    operation_id, node_id, certificate_serial, parent_job_id = identity_hint
    scopes = self._lock_operation_scopes(session, (operation_id,), node_id)
    if scopes is None or scopes[operation_id][0] != parent_job_id:
        raise StaleAgentFence(
            "agent operation lease, certificate, or fence is stale",
            reason=SecurityRefusalReason.STALE_FENCE,
        )
    identity = self._lock_identity(session, node_id, certificate_serial)
    now = self._clock()
    if identity is None or not self._identity_is_active(*identity, now):
        raise StaleAgentFence(
            "agent operation lease, certificate, or fence is stale",
            reason=SecurityRefusalReason.STALE_FENCE,
        )
    node, certificate = identity
    self._verify_contact_source(source, node, certificate)
    parent = session.get(Job, parent_job_id)
    operation = session.scalar(
        select(StoredOperation)
        .where(StoredOperation.id == operation_id)
        .execution_options(populate_existing=True)
    )
    if (
        parent is None
        or (
            parent.state not in job_states.IN_FLIGHT
            and (operation is None or not is_deferred_stop(parent, operation))
        )
        or node.node_id not in column_value(parent, "targets")
    ):
        raise StaleAgentFence(
            "agent operation lease, certificate, or fence is stale",
            reason=SecurityRefusalReason.STALE_FENCE,
        )
    if operation is None:
        raise StaleAgentFence(
            "agent operation lease, certificate, or fence is stale",
            reason=SecurityRefusalReason.STALE_FENCE,
        )
    if (
        self._target_scope(column_value(parent, "targets")) != scopes[operation_id][1]
        or operation.parent_job_id != parent_job_id
        or operation.node_id != node.node_id
        or operation.authority_revision != parent.authority_revision
        or (
            operation.kind in _WORKLOAD_INTENT_OPERATIONS
            and operation.workload_intent_ordinal is None
        )
        or (
            operation.kind in _WORKLOAD_INTENT_OPERATIONS
            and operation.workload_intent_ordinal
            != column_field(parent, "payload", "workload_intent_ordinal")
        )
        or (
            (intent := fencing_intent(operation)) is not None
            and intent != node.workload_intent_ordinal
            # A cleanup order keeps the intent it was admitted under.
            and operation.kind not in CLEANUP_KINDS
            and not (
                allow_superseded_cancellation
                and intent < node.workload_intent_ordinal
                and column_is_document(parent, "result")
                and column_field(parent, "result", "cancel_requested") is True
            )
        )
        or node.state != NodeIdentityState.ACTIVE
        or node.revoked_at is not None
        or not cancellation_stop_current(session, parent, operation)
    ):
        raise StaleAgentFence(
            "agent operation lease, certificate, or fence is stale",
            reason=SecurityRefusalReason.STALE_FENCE,
        )
    attempt = session.scalar(
        select(AgentOperationAttempt)
        .where(
            AgentOperationAttempt.fence == token,
            AgentOperationAttempt.operation_id == operation.id,
        )
        .execution_options(populate_existing=True)
    )
    if (
        attempt is None
        or operation.state != LifecycleState.RUNNING
        or attempt.operation_id != operation.id
        or operation.current_attempt != attempt.attempt
        or attempt.state != LifecycleState.RUNNING
        or (
            _aware(attempt.lease_deadline) <= _aware(now)
            and not (
                allow_lapsed_renewal
                # The exact fence that holds the attempt may re-acquire it
                # while the operation's own immutable start budget is still
                # open.  The lease still decides when another owner may take
                # over, so this restores a healthy executor without opening
                # the fence to anyone else.
                and _lapsed_renewal_allowed(operation, attempt, now)
            )
        )
    ):
        raise StaleAgentFence(
            "agent operation lease, certificate, or fence is stale",
            reason=SecurityRefusalReason.STALE_FENCE,
        )
    # Cond-update guards run under the caller's own lock_timeout budget
    # (``_finish`` sets DATABASE_WAIT_BUDGETS.lock_timeout_ms) so a heartbeat
    # never turns a brief lock wait into a false 409 StaleAgentFence.
    expected_op_intent = operation.workload_intent_ordinal
    op_guarded = session.execute(
        update(StoredOperation)
        .where(
            StoredOperation.id == operation.id,
            StoredOperation.state == LifecycleState.RUNNING,
            StoredOperation.current_attempt == attempt.attempt,
            StoredOperation.authority_revision == parent.authority_revision,
            StoredOperation.workload_intent_ordinal.is_(None)
            if expected_op_intent is None
            else StoredOperation.workload_intent_ordinal == expected_op_intent,
        )
        .values(state=StoredOperation.state)
        .execution_options(synchronize_session=False)
    )
    attempt_guarded = (
        session.execute(
            update(AgentOperationAttempt)
            .where(
                AgentOperationAttempt.id == attempt.id,
                AgentOperationAttempt.operation_id == operation.id,
                AgentOperationAttempt.attempt == attempt.attempt,
                AgentOperationAttempt.fence == token,
                AgentOperationAttempt.state == LifecycleState.RUNNING,
            )
            .values(state=AgentOperationAttempt.state)
            .execution_options(synchronize_session=False)
        )
        if getattr(op_guarded, "rowcount", 0) == 1
        else None
    )
    if (
        getattr(op_guarded, "rowcount", 0) != 1
        or attempt_guarded is None
        or getattr(attempt_guarded, "rowcount", 0) != 1
    ):
        raise StaleAgentFence(
            "agent operation lease, certificate, or fence is stale",
            reason=SecurityRefusalReason.STALE_FENCE,
        )
    operation = session.get(StoredOperation, operation.id, populate_existing=True)
    attempt = session.get(AgentOperationAttempt, attempt.id, populate_existing=True)
    if (
        operation is None
        or attempt is None
        or operation.state != LifecycleState.RUNNING
        or operation.current_attempt != attempt.attempt
        or attempt.state != LifecycleState.RUNNING
        or (
            _aware(attempt.lease_deadline) <= _aware(now)
            and not (
                allow_lapsed_renewal
                and _lapsed_renewal_allowed(operation, attempt, now)
            )
        )
    ):
        raise StaleAgentFence(
            "agent operation lease, certificate, or fence is stale",
            reason=SecurityRefusalReason.STALE_FENCE,
        )
    self._record_contact(session, node, certificate, now, None, None, None, source)
    return operation, attempt


def _record_contact(
    session: Session,
    node: AgentNode,
    certificate: AgentCertificate,
    now: datetime,
    runtime_identity: AgentRuntimeIdentity | None,
    preflight_fingerprint: str | None,
    hostname: str | None,
    source: AgentSource | None = None,
) -> None:
    """Record this contact with one upsert of the contact row.

    One write per transaction: PostgreSQL re-checks the foreign key of a row
    written twice in one transaction, taking KEY SHARE on the node row that
    admission locks FOR UPDATE NOWAIT.
    """
    # A new accepted contact replaces the old stamp even after clock rollback.
    contact_time = _aware(now)
    digest = None
    if runtime_identity is not None:
        record_runtime(
            node, runtime_identity, preflight_fingerprint, hostname, contact_time
        )
        digest = hashlib.sha256(
            canonical_message(
                {
                    "certificate_fingerprint": certificate.fingerprint,
                    "certificate_serial": certificate.serial,
                    "node_id": node.node_id,
                    "observed_at": contact_time.isoformat(),
                    "hostname": hostname,
                    "runtime_identity": runtime_identity,
                }
            )
        ).hexdigest()
    record_contact(
        session,
        node.node_id,
        last_seen_at=contact_time,
        protocol_version=None if digest is None else AGENT_PROTOCOL_VERSION,
        contact_certificate_serial=(
            None if digest is None and source is None else certificate.serial
        ),
        contact_observation_digest=digest,
        # The address was validated against the management policy at ingress.
        management_address=None if source is None else source.management_address,
        management_observed_at=None if source is None else contact_time,
    )


def _runtime_identity(
    value: object,
) -> AgentRuntimeIdentity:
    if value is None:
        raise InvalidValue(
            "agent runtime identity is required",
            reason=InvalidRequestReason.INCOMPLETE,
        )
    try:
        return AgentRuntimeIdentity.model_validate(value)
    except (TypeError, ValidationError) as error:
        raise InvalidValue(
            "agent runtime identity is invalid",
            reason=InvalidRequestReason.MALFORMED,
        ) from error


def _verify_contact_source(
    source: AgentSource | None,
    node: AgentNode,
    certificate: AgentCertificate,
) -> None:
    if source is None:
        return
    identity = source.identity
    if (
        identity.node_id != node.node_id
        or identity.certificate_serial != certificate.serial
        or identity.certificate_fingerprint != certificate.fingerprint
        or identity.verified is not True
    ):
        raise AgentContactIdentityMismatch(
            "agent contact source does not match its locked identity",
            reason=SecurityRefusalReason.AGENT_IDENTITY_MISMATCH,
        )


def _fence_token(fence: object) -> str:
    if isinstance(fence, str):
        return fence
    if isinstance(fence, (AgentClaim, AgentProgress, AgentResult)):
        return fence.fence
    raise StaleAgentFence(
        "agent operation lease, certificate, or fence is stale",
        reason=SecurityRefusalReason.STALE_FENCE,
    )


def _reason(reason: str | None) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise InvalidValue(
            "failure reason is required", reason=InvalidRequestReason.INCOMPLETE
        )
    return redact_text(reason)[:1024]


def _lock_identity(
    session: Session,
    node_id: str,
    certificate_serial: str,
) -> tuple[AgentNode, AgentCertificate] | None:
    # Lock the certificate first (the revocation fence) so concurrent contacts
    # using the same certificate serialize before reading the node and its
    # selectin-loaded inventory snapshot. The identity/intent node row is read
    # unlocked: contact traffic must not hold the row admission and publication
    # lock.
    certificate = session.scalar(
        select(AgentCertificate)
        .where(
            AgentCertificate.serial == certificate_serial,
            AgentCertificate.node_id == node_id,
        )
        .with_for_update(of=AgentCertificate)
    )
    if certificate is None:
        return None
    node = session.scalar(
        select(AgentNode)
        .where(AgentNode.node_id == node_id)
        .execution_options(populate_existing=True)
    )
    return None if node is None else (node, certificate)


def _identity_is_active(
    node: AgentNode,
    certificate: AgentCertificate,
    now: datetime,
) -> bool:
    return (
        node.state == NodeIdentityState.ACTIVE
        and node.revoked_at is None
        and certificate.state == CertificateRecordState.ACTIVE
        and certificate.revoked_at is None
        and _aware(certificate.not_before) <= _aware(now)
        and _aware(certificate.not_after) > _aware(now)
    )

"""Claim authority for the node-scoped agent queue."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentFailureResult, AgentOperation
from vonk_agent_protocol.build_import import RecipeBuildRequest
from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.contracts import AgentResult, AgentUpgradePayload
from vonk_agent_protocol.lifecycle_vocabulary import (
    FailureCode,
    InvalidRequestReason,
    LifecycleState,
    RunAdmissionCode,
    WaitReason,
)
from vonk_agent_protocol.reason_codes.recipes import RecipeBuildCode
from vonk_agent_protocol.recipe_jobs import RecipeJobRunRequest
from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control import agent_operation_states
from vonk_control.agent_jobs.contracts import _TERMINAL_PARENT_STATES
from vonk_control.agent_jobs.endings import end_unobserved_order
from vonk_control.agent_jobs.evidence import _failure_result
from vonk_control.agent_jobs.predicates import _claim_refusal_reason
from vonk_control.agent_jobs.reconciler_writes import guard_operation
from vonk_control.agent_jobs.retry import (
    _retry_authorized_for_current_attempt,
    schedule_agent_upgrade_retry,
)
from vonk_control.agent_jobs.stored import (
    column_field,
    column_is_document,
    column_value,
)
from vonk_control.agent_operation_facts import (
    _WORKLOAD_INTENT_OPERATIONS,
    aware,
    fencing_intent,
)
from vonk_control.agent_upgrades.package_activation import matches_receipt
from vonk_control.cancelled_runtime import cancellation_stop_current
from vonk_control.conditional_update import conditional_update
from vonk_control.gpu.health import gpu_health_reason
from vonk_control.inventory.repository import (
    INVENTORY_MAX_AGE_SECONDS,
    InventoryRepository,
)
from vonk_control.lifecycle.agent_operation import (
    AgentOperationAdapter,
)
from vonk_control.lifecycle.evidence import BookkeepingReason, retire_as_unknown
from vonk_control.lifecycle.types import Outcome, Reported
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.models.operations import AgentOperationAttempt
from vonk_control.offline_stops import is_deferred_stop
from vonk_control.operations.blockers import make_blocker
from vonk_control.own_cleanup import CLEANUP_KINDS
from vonk_control.recipe_builds.common import (
    BUILD_ARTIFACT_FORMAT,
    _build_disk_envelope,
    _build_disk_reserve,
)
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    parse_stored_build_policy,
)
from vonk_control.recipe_operations.observation_helpers import reinstall_in_flight
from vonk_control.recovery_policy import WAIT_STEP
from vonk_control.reservations.disk import outstanding_disk_charges
from vonk_control.spark_disk import spark_free_bytes
from vonk_control.waits.persisted import schedule_wait

if TYPE_CHECKING:
    from vonk_control.agent_jobs.service import AgentJobService


def recipe_build_disk_wait(
    service: AgentJobService,
    session: Session,
    node_id: str,
    payload: RecipeBuildRequest,
    now: datetime,
) -> RecipeBuildCode | None:
    """Re-reserve a parked build's disk under the dispatcher's node lock.

    Read-time accounting drops its envelope between attempts. A load may have
    used that capacity, so a retry must fit again before its running state
    restores the full charge in the same transaction.
    """
    try:
        snapshot = InventoryRepository(service._sessions).latest(
            node_id,
            now=now,
            maximum_age=INVENTORY_MAX_AGE_SECONDS,
            _session=session,
        )
    except KeyError:
        return RecipeBuildCode.INVENTORY_MISSING
    if snapshot.stale:
        return RecipeBuildCode.INVENTORY_STALE
    required = _build_disk_envelope(
        base_image_bytes=payload.base_image_storage_bytes,
        source_bytes=payload.source_bundle_bytes,
        temporary_bytes=payload.limits.temporary_bytes,
        output_bytes=payload.limits.output_bytes,
    ) + _build_disk_reserve(snapshot.disk_total_bytes)
    reserved = sum(
        charge.amount_bytes
        for charge in outstanding_disk_charges(
            session,
            node_id,
            inventory_observed_at=snapshot.received_at,
            excluded_build_ids=(str(payload.build_id),),
        )
    )
    free = spark_free_bytes(
        snapshot.disk_free_bytes,
        snapshot.unused_model_bytes,
        snapshot.unused_compile_cache_bytes,
    )
    return RecipeBuildCode.INSUFFICIENT_DISK if free - reserved < required else None


def _reconcile_agent_upgrade(
    self: AgentJobService,
    session: Session,
    node_id: str,
    now: datetime,
    runtime_identity: AgentRuntimeIdentity,
    *,
    operation_id: str | None,
    parent_job_id: str | None,
) -> None:
    if operation_id is None:
        return
    operation = session.scalar(
        select(StoredOperation)
        .where(
            StoredOperation.id == operation_id,
            StoredOperation.parent_job_id == parent_job_id,
            StoredOperation.node_id == node_id,
            StoredOperation.kind == AgentOperation.AGENT_UPGRADE.value,
            StoredOperation.state.in_(agent_operation_states.LIVE),
        )
        .order_by(StoredOperation.created_at, StoredOperation.id)
        .execution_options(populate_existing=True)
        .limit(1)
    )

    receipt = runtime_identity.package_activation
    if operation is None or operation.current_attempt == 0 or receipt is None:
        return
    payload = column_value(operation, "payload")
    if not isinstance(payload, AgentUpgradePayload):
        attempt = AgentOperationAdapter.attempt_of(session, operation)
        if not guard_operation(session, operation, attempt):
            return
        operation = session.get(StoredOperation, operation.id, populate_existing=True)
        if operation is None or operation.state not in agent_operation_states.LIVE:
            return
        attempt = AgentOperationAdapter.attempt_of(session, operation)
        end_unobserved_order(
            self,
            session,
            operation,
            attempt,
            session.get(Job, operation.parent_job_id),
            now,
            reason=WaitReason.JOB_STATE_UNCERTAIN,
            note="stored upgrade payload is damaged",
        )
        return
    if not matches_receipt(receipt, payload, node_id):
        return
    if receipt.phase in {"rolled_back", "rollback_failed"}:
        if (
            receipt.phase == "rolled_back"
            and runtime_identity.binary_digest != payload.rollback.source.binary_sha256
        ):
            return
        current = session.scalar(
            select(AgentOperationAttempt)
            .where(
                AgentOperationAttempt.operation_id == operation.id,
                AgentOperationAttempt.attempt == operation.current_attempt,
            )
            .execution_options(populate_existing=True)
        )
        # The same terminal receipt is reported until the next install.
        # It must not revoke an operator-authorized retry of that outcome.
        if (
            _retry_authorized_for_current_attempt(operation)
            and current is not None
            and column_is_document(current, "result")
            and column_field(current, "result", "package_activation") == receipt
        ):
            return
        if not guard_operation(session, operation, current):
            return
        operation = session.get(StoredOperation, operation.id, populate_existing=True)
        if operation is None or operation.state not in agent_operation_states.LIVE:
            return
        current = (
            session.get(AgentOperationAttempt, current.id, populate_existing=True)
            if current is not None
            else None
        )
        if (
            _retry_authorized_for_current_attempt(operation)
            and current is not None
            and column_is_document(current, "result")
            and column_field(current, "result", "package_activation") == receipt
        ):
            return
        if current is not None:
            AgentOperationAdapter.record_report(
                current,
                "failed",
                AgentFailureResult(
                    reason="agent package " + receipt.phase,
                    package_activation=receipt,
                ),
            )
        # The helper restored (or tried to restore) the rollback source.
        # Retry this Spark behind the dpkg safety fence while the rollout
        # continues with the next one.
        schedule_agent_upgrade_retry(operation, current, now)
        operation.status_reason = (
            f"Spark package {receipt.phase}; {operation.status_reason}"
        )[:512]
        self._aggregate_parent(session, operation.parent_job_id)
        return
    if receipt.phase != "acknowledged" or (
        runtime_identity.build_digest
        != column_field(operation, "payload", "target_build_digest")
        or runtime_identity.binary_digest
        != column_field(operation, "payload", "target_binary_digest")
        or runtime_identity.architecture
        != column_field(operation, "payload", "architecture")
    ):
        return
    evidence = {
        "architecture": runtime_identity.architecture,
        "binary_digest": runtime_identity.binary_digest,
        "build_digest": runtime_identity.build_digest,
        "package_sha256": column_field(operation, "payload", "package_sha256"),
        "package_version": column_field(operation, "payload", "package_version"),
        "status": "upgraded",
        "activation_receipt": receipt.model_dump(mode="json"),
    }
    attempt = session.scalar(
        select(AgentOperationAttempt)
        .where(
            AgentOperationAttempt.operation_id == operation.id,
            AgentOperationAttempt.attempt == operation.current_attempt,
        )
        .execution_options(populate_existing=True)
    )
    if (
        attempt is None
        or attempt.state not in agent_operation_states.ATTEMPT_REPORTABLE
    ):
        return
    if not guard_operation(session, operation, attempt):
        return
    operation = session.get(StoredOperation, operation.id, populate_existing=True)
    attempt = session.get(AgentOperationAttempt, attempt.id, populate_existing=True)
    if (
        operation is None
        or attempt is None
        or operation.state not in agent_operation_states.LIVE
        or operation.current_attempt != attempt.attempt
        or attempt.state not in agent_operation_states.ATTEMPT_REPORTABLE
    ):
        return
    message = AgentResult.model_validate(
        {"fence": attempt.fence, "state": "succeeded", "result": evidence}
    )
    # Preserve explicit helper failures as truthful attempt audit. Exact
    # contact reconciles the operation projection, not the historical fact
    # that the signed helper attempt returned failure.
    if attempt.state != LifecycleState.FAILED:
        AgentOperationAdapter.record_report(attempt, "succeeded", message.result)
    AgentOperationAdapter(session).settle(
        operation, attempt, None, Reported(Outcome.DONE), now
    )
    if self._result_consumer is not None:
        self._result_consumer(session, operation, attempt, message)
    self._aggregate_parent(session, operation.parent_job_id)


def _recipe_build_runtime_matches(
    session: Session,
    operation: StoredOperation,
    runtime_identity: AgentRuntimeIdentity,
) -> bool:
    build_id = column_field(operation, "payload", "build_id")
    build = session.get(RecipeBuild, build_id) if isinstance(build_id, str) else None
    try:
        report = parse_stored_build_policy(build.policy_report) if build else None
    except RecipeExecutionContractError:
        return False
    return bool(
        build is not None
        and build.builder_node_id == operation.node_id
        and report is not None
        and report.builder_binary_digest == runtime_identity.binary_digest
        and report.artifact_format == BUILD_ARTIFACT_FORMAT
    )


def _reject_recipe_build_claim(
    self: AgentJobService,
    session: Session,
    operation: StoredOperation,
    certificate_serial: str,
    now: datetime,
) -> None:
    reason = _failure_result(
        FailureCode.RECIPE_BUILD_FAILED.value,
        "builder runtime identity changed before claim",
        uncertain=False,
    )
    fence = str(uuid.uuid4())
    attempt = AgentOperationAdapter(session).reject_attempt(
        operation, certificate_serial, fence, now, result=reason
    )
    session.flush()
    if self._result_consumer is not None:
        self._result_consumer(
            session,
            operation,
            attempt,
            AgentResult.model_validate_json(
                canonical_message({"fence": fence, "state": "failed", "result": reason})
            ),
        )
    self._aggregate_parent(session, operation.parent_job_id)


def _claim_has_authority(
    self: AgentJobService,
    session: Session,
    operation: StoredOperation,
    now: datetime,
    *,
    node: AgentNode,
    locked_targets: tuple[str, ...],
) -> bool:
    job = session.get(Job, operation.parent_job_id)
    if job is None:
        # An order whose parent job is gone has no authority to be claimed;
        # it is recorded and the Spark is simply offered no work for it.
        retire_as_unknown(
            "agent-job.claim",
            operation.id,
            BookkeepingReason.ROW_INCOMPLETE,
            "the agent operation lacks its parent job",
        )
        return False
    if self._target_scope(column_value(job, "targets")) != locked_targets:
        return False
    current_operation = session.scalar(
        select(StoredOperation)
        .where(StoredOperation.id == operation.id)
        .execution_options(populate_existing=True)
    )
    if current_operation is None:
        return False
    unchanged = conditional_update(
        session,
        update(StoredOperation)
        .where(
            StoredOperation.id == current_operation.id,
            StoredOperation.state == current_operation.state,
            StoredOperation.current_attempt == current_operation.current_attempt,
            StoredOperation.authority_revision == current_operation.authority_revision,
            StoredOperation.workload_intent_ordinal.is_(None)
            if current_operation.workload_intent_ordinal is None
            else StoredOperation.workload_intent_ordinal
            == current_operation.workload_intent_ordinal,
        )
        .values(state=StoredOperation.state),
    )
    if not unchanged:
        return False
    current_operation = session.get(
        StoredOperation, operation.id, populate_existing=True
    )
    if current_operation is None:
        return False
    if (
        current_operation.node_id != node.node_id
        or current_operation.node_id not in column_value(job, "targets")
        or current_operation.authority_revision != job.authority_revision
    ):
        self._record_claim_refusal(
            session,
            operation=current_operation,
            job_id=job.id,
            check="operation-authority-stale",
            kind=current_operation.kind,
        )
        return False
    if (
        (
            current_operation.kind in _WORKLOAD_INTENT_OPERATIONS
            and current_operation.workload_intent_ordinal is None
        )
        or (
            current_operation.kind in _WORKLOAD_INTENT_OPERATIONS
            and current_operation.workload_intent_ordinal
            != column_field(job, "payload", "workload_intent_ordinal")
        )
        or (
            # A cleanup order keeps the intent it was admitted under.
            current_operation.kind not in CLEANUP_KINDS
            and fencing_intent(current_operation)
            not in {None, node.workload_intent_ordinal}
        )
    ):
        self._record_claim_refusal(
            session,
            operation=current_operation,
            job_id=job.id,
            check="workload-intent-mismatch",
            kind=current_operation.kind,
            operation_intent=current_operation.workload_intent_ordinal,
            parent_intent=column_field(job, "payload", "workload_intent_ordinal"),
            node_intent=node.workload_intent_ordinal,
        )
        return False
    if (
        column_is_document(job, "result")
        and column_field(job, "result", "cancel_requested") is True
    ):
        self._record_claim_refusal(
            session,
            operation=current_operation,
            job_id=job.id,
            check="parent-cancel-requested",
            kind=current_operation.kind,
        )
        return False

    if not cancellation_stop_current(session, job, current_operation):
        self._record_claim_refusal(
            session,
            operation=current_operation,
            job_id=job.id,
            check=InvalidRequestReason.SUPERSEDED,
            kind=current_operation.kind,
        )
        end_unobserved_order(
            self,
            session,
            current_operation,
            AgentOperationAdapter.attempt_of(session, current_operation),
            job,
            now,
            reason=WaitReason.SCOPE_CHANGED,
            note="inherited cancellation Stop owner changed",
        )
        return False
    if node.state != NodeIdentityState.ACTIVE or node.revoked_at is not None:
        self._record_claim_refusal(
            session,
            operation=current_operation,
            job_id=job.id,
            check="node-not-eligible",
            kind=current_operation.kind,
            node_state=node.state,
        )
        return False
    if job.state in _TERMINAL_PARENT_STATES and not is_deferred_stop(
        job, current_operation
    ):
        self._record_claim_refusal(
            session,
            operation=current_operation,
            job_id=job.id,
            check="parent-not-claimable",
            kind=current_operation.kind,
            parent_state=job.state,
        )
        return False
    return True


def dispatch_wait(
    service: AgentJobService,
    session: Session,
    operation: StoredOperation,
    now: datetime,
) -> bool:
    """Hold an order at dispatch while what it needs is not there yet.

    A job of a held run waits for the reinstall of its installation
    (``reinstall_in_flight``); recipe work waits for healthy GPU inventory.
    Cleanup and exited output still proceed. The wait is scheduled: a held
    order steps aside until its next check, so the next poll claims the order
    behind it (the reinstall, queued before the job), and the wait is bounded
    like any agent order.
    """

    if operation.kind not in {
        AgentOperation.RECIPE_START,
        AgentOperation.RECIPE_BUILD,
        AgentOperation.RECIPE_JOB_RUN,
        AgentOperation.RECIPE_INSTALL,
    }:
        return False
    payload = column_value(operation, "payload")
    if isinstance(payload, RecipeJobRunRequest) and payload.output_delivery_only:
        return False
    install = (
        reinstall_in_flight(session, str(payload.installation_id))
        if isinstance(payload, RecipeJobRunRequest)
        else None
    )
    if install is not None:
        code, detail = (
            RunAdmissionCode.NOT_INSTALLED,
            f"installation {payload.installation_id} is being installed again",
        )
        waiting = f"Waiting for install {install} on {operation.node_id};"
    else:
        try:
            snapshot = InventoryRepository(service._sessions).latest(
                operation.node_id,
                now=now,
                maximum_age=INVENTORY_MAX_AGE_SECONDS,
                _session=session,
            )
        except KeyError:
            snapshot = None  # the owning admission's missing-inventory rule applies
        reason = None if snapshot is None else gpu_health_reason(snapshot.gpu_health)
        if reason is None:
            AgentOperationAdapter.clear_hold_deadline(operation)
            return False
        code, detail = reason
        waiting = f"Waiting for healthy GPU inventory from {operation.node_id};"
    # Persist once, never extend on polling.
    deadline = AgentOperationAdapter.stamp_hold_deadline(operation, now)
    note = f"{code}: {detail} {waiting} deadline {deadline.isoformat()}"
    if aware(now) >= deadline:
        end_unobserved_order(
            service,
            session,
            operation,
            AgentOperationAdapter.attempt_of(session, operation),
            session.get(Job, operation.parent_job_id),
            now,
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
            note=note,
        )
        return True
    next_check = min(now + timedelta(seconds=WAIT_STEP), deadline)
    schedule_wait(
        operation,
        next_check,
        now=now,
        reason=code,
        deadline=deadline,
        detail=detail,
        blockers=[make_blocker(code, detail, node_ids=[operation.node_id])],
    )
    operation.status_reason = _claim_refusal_reason(
        code.value,
        detail=detail,
        node_id=operation.node_id,
        retry_due_at=next_check.isoformat(),
        recovery_deadline=deadline.isoformat(),
    )
    parent = session.get(Job, operation.parent_job_id)
    if parent is not None:
        parent.status_reason = operation.status_reason
    return True

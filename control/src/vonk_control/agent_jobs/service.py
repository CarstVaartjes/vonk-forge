"""Service for the node-scoped agent queue."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Protocol

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.agent_operations import (
    AgentOperation,
    ArtifactDistributionResult,
)
from vonk_agent_protocol.agent_words import ProgressPhase
from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.contracts import (
    AgentClaim,
    AgentDirective,
    AgentProgress,
    AgentResult,
    AgentResultPayload,
    validate_result_for_operation,
)
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason, WaitReason
from vonk_agent_protocol.outcome import (
    OutcomeDone,
    OutcomeFailed,
    OutcomeUnknown,
    UnknownOutcomeError,
)
from vonk_agent_protocol.wire_model import OperationProgress, canonical_message
from vonk_control import agent_operation_states
from vonk_control.agent_jobs.aggregation import (
    _aggregate_parent,
    _aggregate_parent_state,
)
from vonk_control.agent_jobs.claim import _claim_once
from vonk_control.agent_jobs.claim_authority import (
    _claim_has_authority,
    _recipe_build_runtime_matches,
    _reconcile_agent_upgrade,
    _reject_recipe_build_claim,
)
from vonk_control.agent_jobs.claim_notes import (
    _excluded_work_refusal,
    _note_malformed_cancel_flag,
    _record_claim_refusal,
    _refresh_parent_claim_refusal,
    _write_refusal_note,
    record_boundary_refusal,
)
from vonk_control.agent_jobs.claim_notes import claim_next_operation as claim
from vonk_control.agent_jobs.claim_reconcile import (
    _cancel_superseded_operation,
    _claimable_operations,
    _fail_spent_start_budgets,
    _reconcile_dead_running_operation,
    _settle_lapsed,
    _superseded_cancellation_state,
)
from vonk_control.agent_jobs.completion import _report_event, note_report
from vonk_control.agent_jobs.contracts import (
    AgentConfigurationConflict,
    AgentFence,
    AgentResultRefused,
    ResultConsumer,
    SupersededAgentEffect,
)
from vonk_control.agent_jobs.endings import end_unobserved_order
from vonk_control.agent_jobs.evidence import sanitized_failure_report
from vonk_control.agent_jobs.heartbeat import heartbeat, known_superseded_cancellation
from vonk_control.agent_jobs.identity import (
    _active,
    _fence_token,
    _identity_is_active,
    _lock_identity,
    _reason,
    _record_contact,
    _runtime_identity,
    _verify_contact_source,
)
from vonk_control.agent_jobs.orchestration import (
    enqueue,
    enqueue_in_session,
    notify_available,
)
from vonk_control.agent_jobs.predicates import _document
from vonk_control.agent_jobs.reconcile import (
    _order_reconciler,
    _sweep_lapsed_attempts,
    _sweep_would_act,
    reconcile_orders,
)
from vonk_control.agent_jobs.results import (
    fail,
    record_late_result,
    record_result,
    succeed,
)
from vonk_control.agent_jobs.retirement import operator_resume_candidates_in_session
from vonk_control.agent_jobs.retry import superseded_cancellation_deadline
from vonk_control.agent_jobs.scope import (
    _lock_operation_scopes,
    _lock_target_scopes,
    _target_scope,
)
from vonk_control.agent_jobs.stored import column_value
from vonk_control.agent_jobs.supersession import (
    abandon_superseded_idempotent_operations_in_session,
    assess_superseded_agent_effects_in_session,
    request_run_job_cancellation_in_session,
    request_superseded_workload_cancellation_in_session,
)
from vonk_control.agent_jobs.waits import refresh_queue_waits
from vonk_control.agent_operation_facts import aware as _aware
from vonk_control.agent_operation_facts import fencing_intent
from vonk_control.agent_outcome import stored_report
from vonk_control.auth import AgentSource
from vonk_control.categorized_errors import InvalidType, InvalidValue
from vonk_control.jobs.agent_contract import ClaimFacts
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.reconciler import Reconciler
from vonk_control.lifecycle.types import Reported
from vonk_control.models.fleet import AgentCertificate, AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.models.operations import AgentOperationAttempt
from vonk_control.operations.contract import validate_progress_update
from vonk_control.operations.progress import (
    progress_document,
    sample_progress,
    stored_progress,
)
from vonk_control.optimistic import Stale, transition
from vonk_control.own_cleanup import CLEANUP_KINDS
from vonk_control.settings import DATABASE_WAIT_BUDGETS


class _RolloutAdvancer(Protocol):
    def __call__(
        self, session: Session, parent: Job, *, lock_rows: bool = True
    ) -> None: ...


class AgentJobService:
    """Transactional queue with focused persistence and orchestration modules."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        clock: Callable[[], datetime],
        result_consumer: ResultConsumer | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if result_consumer is not None and not callable(result_consumer):
            raise InvalidType(
                "agent result consumer must be callable",
                reason=InvalidRequestReason.MALFORMED,
            )
        self._sessions = sessions
        self._clock = clock
        self._monotonic = monotonic
        self._result_consumer = result_consumer
        self._advance_rollout: _RolloutAdvancer | None = None
        self._reconcile_rollouts: Callable[[int], bool] | None = None
        self._advance_node: Callable[[str], None] | None = None
        self._configuration_lock = threading.Lock()
        self._started = False
        self._reconciler: Reconciler[StoredOperation] | None = None
        self._order_sweep_cursor: str | None = None
        self._order_sweep_retry_at: dict[str, datetime] = {}
        self._queue_wait_cursor: str | None = None
        # SQLite ignores row locks. This only prevents same-service test races;
        # PostgreSQL correctness is provided by the database locks below.
        self._claim_lock = threading.RLock()
        self._available = threading.Condition()

    def enqueue(
        self,
        parent_job_id: str,
        node_id: str,
        operation: str,
        authority_revision: str,
        payload: object,
    ) -> StoredOperation:
        return enqueue(
            self, parent_job_id, node_id, operation, authority_revision, payload
        )

    def enqueue_in_session(
        self,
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
        return enqueue_in_session(
            self,
            session,
            parent_job_id,
            node_id,
            operation,
            authority_revision,
            payload,
            operation_id=operation_id,
            lock_rows=lock_rows,
        )

    def notify_available(self) -> None:
        return notify_available(self)

    def reconcile_orders(self, limit: int = 100) -> bool:
        return reconcile_orders(self, limit)

    def _order_reconciler(self) -> Reconciler[StoredOperation]:
        return _order_reconciler(self)

    def _sweep_lapsed_attempts(
        self, limit: int, operation_id: str | None = None
    ) -> bool:
        return _sweep_lapsed_attempts(self, limit, operation_id)

    def _sweep_would_act(self, operation_id: str, node_id: str) -> bool:
        return _sweep_would_act(self, operation_id, node_id)

    @staticmethod
    def request_superseded_workload_cancellation_in_session(
        session: Session, targets: Sequence[str], ordinal: int, now: datetime
    ) -> None:
        return request_superseded_workload_cancellation_in_session(
            session, targets, ordinal, now
        )

    @staticmethod
    def request_run_job_cancellation_in_session(
        session: Session,
        run_id: str,
        targets: Sequence[str],
        ordinal: int,
        now: datetime,
    ) -> None:
        return request_run_job_cancellation_in_session(
            session, run_id, targets, ordinal, now
        )

    @staticmethod
    def abandon_superseded_idempotent_operations_in_session(
        session: Session, targets: Sequence[str], ordinal: int, now: datetime
    ) -> int:
        return abandon_superseded_idempotent_operations_in_session(
            session, targets, ordinal, now
        )

    @staticmethod
    def assess_superseded_agent_effects_in_session(
        session: Session, targets: Sequence[str], current_ordinal: int, now: datetime
    ) -> tuple[SupersededAgentEffect, ...]:
        return assess_superseded_agent_effects_in_session(
            session, targets, current_ordinal, now
        )

    def set_result_consumer(self, consumer: ResultConsumer) -> None:
        """Bind projection consumption once, before the queue serves any work."""
        if not callable(consumer):
            raise InvalidType(
                "agent result consumer must be callable",
                reason=InvalidRequestReason.MALFORMED,
            )
        with self._configuration_lock:
            if self._result_consumer is not None:
                raise AgentConfigurationConflict(
                    "agent result consumer is already configured",
                    reason=InvalidRequestReason.IMMUTABLE,
                )
            if self._started:
                raise AgentConfigurationConflict(
                    "agent job service has already started",
                    reason=InvalidRequestReason.IMMUTABLE,
                )
            self._result_consumer = consumer

    def set_rollout_owner(
        self,
        advance: _RolloutAdvancer,
        advance_node: Callable[[str], None],
        *,
        reconcile: Callable[[int], bool] | None = None,
    ) -> None:
        """Bind the agent-upgrade rollout owner.

        ``advance`` owns an agent-upgrade parent's projection inside the
        caller's transaction; ``advance_node`` resumes deferred rollouts when a
        Spark polls.  The rollout never waits for an operator.
        """

        with self._configuration_lock:
            self._advance_rollout = advance
            self._advance_node = advance_node
            self._reconcile_rollouts = reconcile

    def _mark_started(self) -> None:
        with self._configuration_lock:
            self._started = True

    def claim(
        self,
        node_id: str,
        certificate_serial: str,
        wait_seconds: float = 0,
        *,
        runtime_identity: object,
        preflight_fingerprint: str | None = None,
        hostname: str | None = None,
        source: AgentSource | None = None,
        claim_fence: str | None = None,
    ) -> AgentClaim | None:
        return claim(
            self,
            node_id,
            certificate_serial,
            wait_seconds,
            runtime_identity=runtime_identity,
            preflight_fingerprint=preflight_fingerprint,
            hostname=hostname,
            source=source,
            claim_fence=claim_fence,
        )

    def _record_claim_refusal(
        self,
        session: Session,
        *,
        operation: StoredOperation | None,
        job_id: str | None,
        check: str,
        **facts: object,
    ) -> None:
        return _record_claim_refusal(
            self, session, operation=operation, job_id=job_id, check=check, **facts
        )

    def _write_refusal_note(
        self,
        session: Session,
        *,
        operation: StoredOperation | None,
        job_id: str | None,
        reason: str,
    ) -> None:
        return _write_refusal_note(
            session, operation=operation, job_id=job_id, reason=reason
        )

    def _note_malformed_cancel_flag(
        self, session: Session, operation: StoredOperation
    ) -> None:
        return _note_malformed_cancel_flag(self, session, operation)

    @staticmethod
    def _refresh_parent_claim_refusal(
        session: Session, operation: StoredOperation, now: datetime
    ) -> None:
        return _refresh_parent_claim_refusal(session, operation, now)

    def record_boundary_refusal(
        self,
        fence: str,
        *,
        boundary: str,
        check: str,
        **facts: object,
    ) -> bool:
        return record_boundary_refusal(
            self, fence, boundary=boundary, check=check, **facts
        )

    def _excluded_work_refusal(
        self,
        session: Session,
        node: AgentNode,
        now: datetime,
    ) -> tuple[StoredOperation, str, ClaimFacts] | None:
        return _excluded_work_refusal(self, session, node, now)

    def _cancel_superseded_operation(
        self,
        session: Session,
        operation: StoredOperation,
        parent: Job,
        now: datetime,
        *,
        superseded_by: int | None,
        disarmed: bool,
    ) -> None:
        return _cancel_superseded_operation(
            self,
            session,
            operation,
            parent,
            now,
            superseded_by=superseded_by,
            disarmed=disarmed,
        )

    def _superseded_cancellation_state(
        self,
        session: Session,
        old: StoredOperation,
        operation: StoredOperation,
        now: datetime,
    ) -> str:
        return _superseded_cancellation_state(self, session, old, operation, now)

    def _reconcile_dead_running_operation(
        self,
        session: Session,
        operation: StoredOperation,
        attempt: AgentOperationAttempt | None,
        node: AgentNode,
        now: datetime,
        *,
        superseded_by: int | None,
        lock_parent: bool = True,
    ) -> None:
        return _reconcile_dead_running_operation(
            self,
            session,
            operation,
            attempt,
            node,
            now,
            superseded_by=superseded_by,
            lock_parent=lock_parent,
        )

    def _settle_lapsed(
        self,
        session: Session,
        operation: StoredOperation,
        attempt: AgentOperationAttempt | None,
        reason: str,
        now: datetime,
    ) -> None:
        return _settle_lapsed(session, operation, attempt, reason, now)

    @staticmethod
    def _claimable_operations(node_id: str, now: datetime):
        return _claimable_operations(node_id, now)

    def _fail_spent_start_budgets(
        self, session: Session, node_id: str, now: datetime
    ) -> int:
        return _fail_spent_start_budgets(self, session, node_id, now)

    def _claim_once(
        self,
        node_id: str,
        certificate_serial: str,
        runtime_identity: AgentRuntimeIdentity,
        preflight_fingerprint: str | None,
        hostname: str | None,
        source: AgentSource | None,
        claim_fence: str | None = None,
    ) -> AgentClaim | None:
        return _claim_once(
            self,
            node_id,
            certificate_serial,
            runtime_identity,
            preflight_fingerprint,
            hostname,
            source,
            claim_fence,
        )

    def _reconcile_agent_upgrade(
        self,
        session: Session,
        node_id: str,
        now: datetime,
        runtime_identity: AgentRuntimeIdentity,
        *,
        operation_id: str | None,
        parent_job_id: str | None,
    ) -> None:
        return _reconcile_agent_upgrade(
            self,
            session,
            node_id,
            now,
            runtime_identity,
            operation_id=operation_id,
            parent_job_id=parent_job_id,
        )

    @staticmethod
    def _recipe_build_runtime_matches(
        session: Session,
        operation: StoredOperation,
        runtime_identity: AgentRuntimeIdentity,
    ) -> bool:
        return _recipe_build_runtime_matches(session, operation, runtime_identity)

    def _reject_recipe_build_claim(
        self,
        session: Session,
        operation: StoredOperation,
        certificate_serial: str,
        now: datetime,
    ) -> None:
        return _reject_recipe_build_claim(
            self, session, operation, certificate_serial, now
        )

    def _claim_has_authority(
        self,
        session: Session,
        operation: StoredOperation,
        now: datetime,
        *,
        node: AgentNode,
        locked_targets: tuple[str, ...],
    ) -> bool:
        return _claim_has_authority(
            self, session, operation, now, node=node, locked_targets=locked_targets
        )

    @staticmethod
    def _target_scope(targets: object) -> tuple[str, ...] | None:
        return _target_scope(targets)

    @classmethod
    def _lock_operation_scopes(
        cls,
        session: Session,
        operation_ids: tuple[str, ...],
        node_id: str,
        *,
        nowait: bool = False,
        lock_rows: bool = True,
    ) -> dict[str, tuple[str, tuple[str, ...]]] | None:
        return _lock_operation_scopes(
            cls, session, operation_ids, node_id, nowait=nowait, lock_rows=lock_rows
        )

    @classmethod
    def _lock_target_scopes(
        cls,
        session: Session,
        scopes: dict[str, tuple[str, tuple[str, ...]]],
        node_id: str,
        *,
        nowait: bool = False,
        lock_nodes: bool = True,
        lock_rows: bool = True,
    ) -> bool:
        return _lock_target_scopes(
            session,
            scopes,
            node_id,
            nowait=nowait,
            lock_nodes=lock_nodes,
            lock_rows=lock_rows,
        )

    def heartbeat(
        self,
        fence: AgentFence,
        progress: OperationProgress | None,
        lease_seconds: int,
        *,
        source: AgentSource | None = None,
    ) -> AgentDirective:
        return heartbeat(self, fence, progress, lease_seconds, source=source)

    def known_superseded_cancellation(
        self, fence: AgentProgress, *, source: AgentSource | None = None
    ) -> bool:
        return known_superseded_cancellation(self, fence, source=source)

    def succeed(self, fence: AgentFence, result: AgentResultPayload) -> None:
        return succeed(self, fence, result)

    def fail(
        self, fence: AgentFence, reason: str, *, source: AgentSource | None = None
    ) -> None:
        return fail(self, fence, reason, source=source)

    def record_result(
        self, message: AgentResult, *, source: AgentSource | None = None
    ) -> None:
        return record_result(self, message, source=source)

    def record_late_result(
        self, message: AgentResult, *, source: AgentSource | None = None
    ) -> bool:
        return record_late_result(self, message, source=source)

    def _finish(
        self,
        fence: AgentFence,
        state: str,
        *,
        result: AgentResultPayload | None,
        reason: str | None,
        source: AgentSource | None = None,
    ) -> None:
        self._mark_started()

        def decide(session: Session) -> None:
            optimistic_timeout = None
            if session.get_bind().dialect.name == "postgresql":
                # Identity/target locks still serialize with revocation and
                # admission under their existing bounded security budget.
                optimistic_timeout = session.scalar(text("SHOW lock_timeout"))
                session.execute(
                    text("SELECT set_config('lock_timeout', :timeout, true)"),
                    {"timeout": f"{DATABASE_WAIT_BUDGETS.lock_timeout_ms}ms"},
                )
            operation, attempt = self._active(
                session,
                fence,
                source=source,
                allow_superseded_cancellation=state == "cancelled",
                # An outcome is the same launch decision the heartbeat renewal
                # already allows: an attempt that is still the operation's own
                # current attempt inside its declared readiness budget may report
                # what it observed.  A newer attempt, a stopped attempt, and a
                # spent budget all still refuse it, so this never re-blesses an
                # abandoned effect.
                allow_lapsed_renewal=True,
            )
            if optimistic_timeout is not None:
                session.execute(
                    text("SELECT set_config('lock_timeout', :timeout, true)"),
                    {"timeout": optimistic_timeout},
                )
            now = self._clock()
            node = session.get(AgentNode, operation.node_id)
            parent = session.get(Job, operation.parent_job_id)
            # A cleanup order's outcome is always its own: never superseded.
            superseded = bool(
                node is not None
                and operation.kind not in CLEANUP_KINDS
                and fencing_intent(operation)
                not in {None, node.workload_intent_ordinal}
            )
            if superseded:
                cancellation_deadline = superseded_cancellation_deadline(
                    None if parent is None else column_value(parent, "result")
                )
                if (
                    state != "cancelled"
                    or cancellation_deadline is None
                    or _aware(now) >= cancellation_deadline
                ):
                    end_unobserved_order(
                        self,
                        session,
                        operation,
                        attempt,
                        parent,
                        now,
                        reason=WaitReason.LEASE_LAPSED,
                        note="superseded operation has no completion authority",
                    )
                    return
            if isinstance(fence, AgentResult):
                if fence.state != state or (
                    result is not None and _document(fence.result) != _document(result)
                ):
                    raise InvalidValue(
                        "agent result does not match requested completion",
                        reason=InvalidRequestReason.CONFLICT,
                    )
                message = fence
            else:
                canonical_result = (
                    result if result is not None else {"reason": self._reason(reason)}
                )
                message = AgentResult.model_validate_json(
                    canonical_message(
                        {
                            "fence": attempt.fence,
                            "state": state,
                            "result": canonical_result,
                        }
                    )
                )
            # One reading of the report: a typed outcome is projected to the
            # stored body shape, a legacy body goes through the legacy adapter.
            try:
                message, outcome = stored_report(operation.kind, message)
                validate_result_for_operation(
                    operation.kind,
                    message.result,
                    state=message.state,
                )
            except UnknownOutcomeError:
                raise
            except ValueError as error:
                raise AgentResultRefused(
                    str(error), reason=InvalidRequestReason.MALFORMED
                ) from error
            if state in agent_operation_states.FAILURE_REPORT:
                message = sanitized_failure_report(operation.kind, message)
            if (
                state == "succeeded"
                and operation.kind == AgentOperation.ARTIFACT_DISTRIBUTION.value
                and isinstance(message.result, ArtifactDistributionResult)
            ):
                # Final authoritative evidence closes a last sample that may
                # have been coalesced immediately before result publication.
                retained = stored_progress(attempt)
                final_progress = OperationProgress(
                    phase=ProgressPhase.COMPLETED,
                    # Model receipt bytes exclude Docker pulls; they cannot replace
                    # the order-wide transfer measurement or validate its outcome.
                    completed_bytes=(
                        message.result.downloaded_bytes
                        if retained is None
                        else retained.completed_bytes
                    ),
                    completed_items=None if retained is None else retained.total_items,
                )
                final_progress = validate_progress_update(retained, final_progress)
                attempt.progress = progress_document(
                    sample_progress(retained, final_progress, _aware(now))
                )
            adapter = AgentOperationAdapter(
                session, resume_candidates=operator_resume_candidates_in_session
            )
            adapter.record_report(attempt, state, message.result)
            event = self._report_event(
                operation, attempt, parent, outcome, message.result, now
            )
            adapter.settle(operation, attempt, parent, event, now)
            note_report(session, operation, event, message.result, now)
            if self._result_consumer is not None:
                self._result_consumer(session, operation, attempt, message)
            self._aggregate_parent(session, operation.parent_job_id)
            refresh_queue_waits(session, now, node_id=operation.node_id)

        outcome = transition(self._sessions, decide)
        if isinstance(outcome, Stale):
            raise UnknownOutcomeError(
                "RecipeRun changed; re-plan on the next reconcile tick",
                reason=WaitReason.SCOPE_CHANGED,
            )
        # A result consumer can atomically make the next durable recipe phase
        # queueable; wake long-polling agents only after that transaction commits.
        # A run-switch waiting on the ended parent is woken by ``ChildEndWake``.
        self.notify_available()

    @staticmethod
    def _report_event(
        operation: StoredOperation,
        attempt: AgentOperationAttempt,
        parent: Job | None,
        outcome: OutcomeDone | OutcomeFailed | OutcomeUnknown,
        result: AgentResultPayload,
        now: datetime,
    ) -> Reported:
        return _report_event(operation, attempt, parent, outcome, result, now)

    def _active(
        self,
        session: Session,
        fence: AgentFence,
        *,
        source: AgentSource | None = None,
        allow_superseded_cancellation: bool = False,
        allow_lapsed_renewal: bool = False,
    ) -> tuple[StoredOperation, AgentOperationAttempt]:
        return _active(
            self,
            session,
            fence,
            source=source,
            allow_superseded_cancellation=allow_superseded_cancellation,
            allow_lapsed_renewal=allow_lapsed_renewal,
        )

    @staticmethod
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
        return _record_contact(
            session,
            node,
            certificate,
            now,
            runtime_identity,
            preflight_fingerprint,
            hostname,
            source,
        )

    @staticmethod
    def _runtime_identity(
        value: object,
    ) -> AgentRuntimeIdentity:
        return _runtime_identity(value)

    @staticmethod
    def _verify_contact_source(
        source: AgentSource | None,
        node: AgentNode,
        certificate: AgentCertificate,
    ) -> None:
        return _verify_contact_source(source, node, certificate)

    @staticmethod
    def _fence_token(fence: AgentFence) -> str:
        return _fence_token(fence)

    @staticmethod
    def _reason(reason: str | None) -> str:
        return _reason(reason)

    @staticmethod
    def _lock_identity(
        session: Session,
        node_id: str,
        certificate_serial: str,
    ) -> tuple[AgentNode, AgentCertificate] | None:
        return _lock_identity(session, node_id, certificate_serial)

    @staticmethod
    def _identity_is_active(
        node: AgentNode,
        certificate: AgentCertificate,
        now: datetime,
    ) -> bool:
        return _identity_is_active(node, certificate, now)

    def _aggregate_parent(
        self, session: Session, parent_job_id: str, *, lock_parent: bool = True
    ) -> None:
        return _aggregate_parent(self, session, parent_job_id, lock_parent=lock_parent)

    def _aggregate_parent_state(
        self, session: Session, parent_job_id: str, *, lock_parent: bool = True
    ) -> None:
        return _aggregate_parent_state(
            self, session, parent_job_id, lock_parent=lock_parent
        )

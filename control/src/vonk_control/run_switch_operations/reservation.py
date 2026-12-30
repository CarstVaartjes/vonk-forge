"""Reservation."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import (
    TYPE_CHECKING,
)
from typing import cast as typing_cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
)
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_agent_protocol.state_machines import NodeIdentityState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import ConstraintReplay, admitting
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.bounded_json import require_integer, require_mapping
from vonk_control.failures.classification import (
    error_code,
    error_detail,
    is_definite,
    is_security_failure,
)
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import (
    RunSwitchCleanupIntent,
    RunSwitchIntent,
    RunSwitchJobPayload,
    RunSwitchRunIntent,
    RunSwitchStopIntent,
)
from vonk_control.lifecycle.evidence import Residue
from vonk_control.lifecycle.types import State as _LifecycleState
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.optimistic import Stale, transition
from vonk_control.recipe_builds.cancellation import (
    BuildConsumerError,
    verify_run_switch_build_dependency,
)
from vonk_control.run_switch_contract.operations import RunSwitchOperation
from vonk_control.run_switch_contract.plans import RunSwitchPlan
from vonk_control.run_switch_operations.constants import (
    _FINAL_VERIFICATION_MAX_SECONDS,
    _OBSERVING,
    _OPERATION_KINDS,
    _active_recipe_revision,
)
from vonk_control.run_switch_operations.contracts import ScopeIntentStatus
from vonk_control.run_switch_operations.errors import RunSwitchRequestInvalid
from vonk_control.run_switch_operations.identity_helpers import _string_or_none
from vonk_control.run_switch_operations.image_receipts import (
    _plan_target_node_ids,
    _planned_transfer_bytes,
)
from vonk_control.run_switch_operations.observation_helpers import _same_intent
from vonk_control.run_switch_operations.plan_persistence import (
    _reserve_run_switch_assets,
)
from vonk_control.run_switch_operations.planning_helpers import (
    _aware,
    _digest,
    _now,
    _run_switch_payload,
    _scope_intent_status,
    _stored_job_plan,
)
from vonk_control.run_switch_operations.provider import _ADAPTER
from vonk_control.run_switch_operations.result_helpers import (
    _progress_damaged,
    _read_progress,
)
from vonk_control.run_switch_operations.results import _persisted_result
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import serialize_json_value
from vonk_control.workload_intent import allocate_workload_intent

if TYPE_CHECKING:
    from vonk_control.run_switch_operations.service import RunSwitchOperationService


class ReservationMixin:
    def _apply_plan(
        self,
        plan: RunSwitchPlan,
        *,
        request_key: str,
        actor: str,
        kind: str,
        workload_intent_ordinal: int | None,
        profile_application_id: str | None = None,
        intent: RunSwitchIntent | None = None,
    ) -> RunSwitchOperation:
        service = typing_cast("RunSwitchOperationService", self)
        now = _now(service._clock)
        target_node_ids = _plan_target_node_ids(plan)
        total_bytes, member_totals = _planned_transfer_bytes(plan)
        payload = {
            "schema_version": 2,
            "operation_kind": kind,
            "action": plan.action,
            "plan_digest": plan.plan_digest,
            "plan": plan.model_dump(mode="json"),
            **({"intent": serialize_json_value(intent)} if intent is not None else {}),
            "progress": {
                **(
                    {"profile_application_id": profile_application_id}
                    if profile_application_id is not None
                    else {}
                ),
                "phase_index": 0,
                "item_index": 0,
                "phase": (plan.phases[0].kind if plan.phases else "final_verify"),
                "subphase": (plan.phases[0].subphase if plan.phases else None),
                "completed_phases": [],
                "child_operation_id": None,
                "phase_results": [],
                "completed_bytes": 0,
                "total_bytes": total_bytes,
                "total_bytes_known": total_bytes is not None,
                "members": [
                    {
                        "node_id": node.node_id,
                        "phase": plan.phases[0].kind if plan.phases else None,
                        "state": "pending",
                        "completed_bytes": 0,
                        "total_bytes": member_totals.get(node.node_id),
                        "error": None,
                    }
                    for node in plan.spark_group.nodes
                    if node.node_id in target_node_ids
                ],
            },
        }

        def existing_operation(existing: Job) -> RunSwitchOperation:
            if existing.kind != kind or not _same_intent(existing, intent):
                raise RunSwitchRequestInvalid(
                    RunSwitchCode.REQUEST_KEY_REUSED_DIFFERENTLY,
                    reason=InvalidRequestReason.CONFLICT,
                )
            return service._operation_view(existing)

        def winner() -> RunSwitchOperation | None:
            # Two duplicate applies can both pass the existing-request check:
            # the unique request key picks one, and the other answers with it.
            with service._sessions() as session:
                found = session.scalar(select(Job).where(Job.request_id == request_key))
                return None if found is None else existing_operation(found)

        try:
            with admitting(), service._sessions.begin() as session:
                nodes = list(
                    session.scalars(
                        select(AgentNode)
                        .where(AgentNode.node_id.in_(target_node_ids))
                        .order_by(AgentNode.node_id)
                    )
                )
                if len(nodes) != len(target_node_ids) or (
                    plan.profile_stop_scope is not None
                    and any(
                        node.revoked_at is not None
                        or node.state != NodeIdentityState.ACTIVE
                        for node in nodes
                    )
                ):
                    raise RunSwitchRequestInvalid(
                        "run-switch target Spark scope changed",
                        reason=InvalidRequestReason.CONFLICT,
                    )
                existing = session.scalar(
                    select(Job).where(Job.request_id == request_key)
                )
                if existing is not None:
                    return existing_operation(existing)
                _reserve_run_switch_assets(
                    session,
                    plan,
                    now=now,
                    admitted_load=profile_application_id is not None,
                )
                try:
                    verify_run_switch_build_dependency(session, plan)
                except BuildConsumerError as error:
                    raise RunSwitchRequestInvalid(f"{error.code}: {error}") from error
                if workload_intent_ordinal is None:
                    workload_intent_ordinal = allocate_workload_intent(
                        session, tuple(node.node_id for node in nodes)
                    )
                    service.request_superseded_workload_cancellation_in_session(
                        session,
                        tuple(node.node_id for node in nodes),
                        workload_intent_ordinal,
                        now,
                    )
                elif (
                    type(workload_intent_ordinal) is not int
                    or workload_intent_ordinal < 1
                    or any(
                        node.workload_intent_ordinal != workload_intent_ordinal
                        for node in nodes
                    )
                ):
                    raise RunSwitchRequestInvalid(
                        f"{RunSwitchCode.SUPERSEDED}: Spark scope has a later workload intent",
                        reason=InvalidRequestReason.SUPERSEDED,
                    )
                payload["workload_intent_ordinal"] = workload_intent_ordinal
                payload["progress"]["workload_intent_ordinal"] = workload_intent_ordinal
                payload = require_mapping(
                    serialize_json_value(
                        RunSwitchJobPayload.model_validate_json(
                            canonical_message(payload)
                        )
                    ),
                    "run-switch parent",
                )
                job = _ADAPTER.new_operation(
                    allowed=plan.allowed,
                    id=str(uuid.uuid4()),
                    request_id=request_key,
                    kind=kind,
                    actor=actor,
                    authority_revision=(plan.recipe_content_sha256 or plan.plan_digest),
                    targets=list(target_node_ids),
                    payload_digest=_digest(payload),
                    payload=payload,
                    result=_persisted_result(_read_progress(payload["progress"])),
                    created_at=now,
                    updated_at=now,
                )
                if not plan.allowed:
                    progress = _read_progress(payload["progress"])
                    progress.observation_deadline_at = _aware(
                        job.created_at
                    ) + timedelta(seconds=_FINAL_VERIFICATION_MAX_SECONDS)
                    blocked = "; ".join(reason.code for reason in plan.blockers[:8])
                    _ADAPTER.retry(
                        job,
                        progress,
                        blocked,
                        now,
                        visible=_OBSERVING,
                        record_reason=True,
                        describe=lambda due: (
                            f"{blocked}; next re-plan at {due.isoformat()}"
                        ),
                    )
                    job.result = _persisted_result(progress)
                session.add(job)
                session.flush()
                return service._operation_view(job)
        except ConstraintReplay as duplicate:
            return duplicate.replay(winner)

    def request_superseded_workload_cancellation_in_session(
        self,
        session: Session,
        targets: Sequence[str],
        ordinal: int,
        now: datetime,
    ) -> None:
        """Cancel exact older agent orders in the same ordinal-admission transaction."""

        AgentJobService.request_superseded_workload_cancellation_in_session(
            session, targets, ordinal, now
        )

    def _existing_request_operation(
        self,
        request_key: str,
        *,
        kind: str,
        intent: RunSwitchIntent,
    ) -> RunSwitchOperation | None:
        """Replay a durable operation before re-planning mutable evidence.

        A client may retry after losing the initial response.  Looking up the
        request key first keeps that retry idempotent even if inventory or
        workload state has changed since the original preview.
        """
        service = typing_cast("RunSwitchOperationService", self)

        with service._sessions() as session:
            existing = session.scalar(select(Job).where(Job.request_id == request_key))
            if existing is None:
                return None
            if existing.kind != kind or not _same_intent(existing, intent):
                raise RunSwitchRequestInvalid(
                    RunSwitchCode.REQUEST_KEY_REUSED_DIFFERENTLY,
                    reason=InvalidRequestReason.CONFLICT,
                )
            return service._operation_view(existing)

    def _refresh_blocked_plan(self, operation_id: str, now: datetime) -> bool:
        """Re-plan accepted intent when its current admission evidence was blocked."""
        service = typing_cast("RunSwitchOperationService", self)
        with service._sessions() as session:
            row = session.get(Job, operation_id)
            if row is None or row.kind not in _OPERATION_KINDS:
                return False
            plan = _stored_job_plan(row)
            if _progress_damaged(read_row_column(row, "result")):
                # Unreadable evidence of what was issued is never re-planned
                # from the accepted payload: a Start may already exist.
                return False
            persisted_progress = _read_progress(read_row_column(row, "result"))
            if (
                plan is not None
                and plan.allowed
                and not persisted_progress.force_replan
            ):
                return False
            # Cancellation and newer intent are settled before any re-plan.
            if persisted_progress.cancellation or (
                _scope_intent_status(session, row) != ScopeIntentStatus.CURRENT
            ):
                return False
            due = row.next_action_at
            if due is not None and now < _aware(due):
                return False
            parent = _run_switch_payload(row)
            intent = parent.intent if parent is not None else None
            if intent is None:
                return False
            actor = row.actor
            profile_application_id = _string_or_none(
                persisted_progress.profile_application_id
            )
            unreadable = (
                _unreadable_revision(session, intent.request.recipe_revision_id)
                if isinstance(intent, RunSwitchRunIntent)
                else None
            )

        try:
            if unreadable is not None:
                refreshed = None
            elif isinstance(intent, RunSwitchRunIntent):
                refreshed = service.preview(
                    intent.request,
                    actor=actor,
                    profile_application_id=profile_application_id,
                )
            elif isinstance(intent, RunSwitchStopIntent):
                refreshed = service.preview_stop(intent)
            elif isinstance(intent, RunSwitchCleanupIntent):
                refreshed = service.preview_cleanup(intent)
            else:
                refreshed = service.preview_stop(
                    intent.run_id,
                    profile_stop_scope=intent.profile_stop_scope,
                )
        except UnknownOutcomeError as error:
            service._hold_after_advance_failure(operation_id, error)
            return True
        except (KeyError, TypeError, ValueError, RuntimeError) as error:
            if is_security_failure(error_code(error)) or is_definite(error):
                detail = error_detail(error)

                def fail_invalid(session: Session) -> bool:
                    current = session.get(Job, operation_id)
                    if current is not None:
                        service._mark_failed(current, detail, now=now)
                    return True

                transition(service._sessions, fail_invalid)
                return True
            refreshed = None

        def apply_refresh(session: Session) -> bool:
            current = session.get(Job, operation_id)
            if current is None or current.state not in job_states.words(
                LifecycleState.QUEUED, LifecycleState.RUNNING, LifecycleState.OBSERVING
            ):
                return True
            current_plan = _stored_job_plan(current)
            if _progress_damaged(read_row_column(current, "result")):
                return False
            progress = _read_progress(read_row_column(current, "result"))
            if (
                current_plan is not None
                and current_plan.allowed
                and not progress.force_replan
            ):
                return False
            if progress.cancellation or (
                _scope_intent_status(session, current) != ScopeIntentStatus.CURRENT
            ):
                return False
            if unreadable is not None:
                # A revision the contract no longer reads can never be planned again:
                # this intent ends naming it instead of re-planning it for ever.
                # A new load plans the newest readable revision.
                service._mark_failed(
                    current,
                    f"{RunSwitchCode.RECIPE_UNRESOLVED}: {unreadable}",
                    now=now,
                    failure_code=RunSwitchCode.RECIPE_UNRESOLVED,
                )
                return True
            # Target membership is fenced by the accepted workload ordinal on
            # exactly these Sparks. A refreshed plan naming other Sparks is not
            # this intent; wait (with backoff) until the plan matches again or a
            # newer request supersedes it.
            targets_changed = (refreshed is not None and refreshed.allowed) and sorted(
                _plan_target_node_ids(refreshed)
            ) != sorted(current.targets)
            if refreshed is not None and refreshed.allowed and not targets_changed:
                current_parent = _run_switch_payload(current)
                if current_parent is None:
                    return False
                current.payload = serialize_json_value(
                    current_parent.model_copy(
                        update={"plan": refreshed, "plan_digest": refreshed.plan_digest}
                    )
                )
                current.authority_revision = (
                    refreshed.recipe_content_sha256 or refreshed.plan_digest
                )
                total_bytes, _ = _planned_transfer_bytes(refreshed)
                # Replanned phases are idempotent, and even an unchanged shape
                # does not prove the old phase remains valid under new authority.
                # The new plan starts with no results from the old one and a new
                # child identity generation, so no installation, run, or adopted
                # Start of the old plan can be attributed to the new plan.
                phase_index = 0
                progress.retry_attempt = None
                progress = progress.model_copy(
                    update={
                        "phase_index": phase_index,
                        "item_index": 0,
                        "completed_phases": [],
                        "phase_results": [],
                        "child_operation_id": None,
                        "phase_retry_generation": require_integer(
                            progress.phase_retry_generation or 0,
                            "phase retry generation",
                        )
                        + 1,
                        "phase": refreshed.phases[phase_index].kind
                        if refreshed.phases
                        else "final_verify",
                        "subphase": refreshed.phases[phase_index].subphase
                        if refreshed.phases
                        else None,
                        "completed_bytes": 0,
                        "operation": None,
                        "operation_phase_index": None,
                        "members": [],
                        "total_bytes": total_bytes,
                        "total_bytes_known": total_bytes is not None,
                        "force_replan": False,
                    }
                )
                # The last refusal stays on record: if a fresh plan meets the
                # same refusal again, ``_fail`` retries in place and counts it.
                progress.failed_phase = None
                _ADAPTER.project(
                    current, progress, now, state=_LifecycleState.QUEUED, reason=None
                )
            else:
                progress.observation_deadline_at = _aware(
                    current.created_at
                ) + timedelta(seconds=_FINAL_VERIFICATION_MAX_SECONDS)
                reasons = (
                    RunSwitchCode.PLAN_TARGETS_CHANGED
                    if targets_changed
                    else "; ".join(reason.code for reason in refreshed.blockers[:8])
                    if refreshed is not None
                    else RunSwitchCode.PLAN_REFRESH_UNAVAILABLE
                )
                _ADAPTER.retry(
                    current,
                    progress,
                    reasons,
                    now,
                    visible=_OBSERVING,
                    record_reason=True,
                    describe=lambda due: (
                        f"{reasons}; next re-plan at {due.isoformat()}"
                    ),
                )
            current.version += 1
            current.result = _persisted_result(progress)
            current_parent = _run_switch_payload(current)
            if current_parent is None:
                return False
            current.payload = serialize_json_value(
                current_parent.model_copy(update={"progress": progress})
            )
            current.payload_digest = _digest(current.payload)
            current.updated_at = now
            return True

        applied = transition(service._sessions, apply_refresh)
        if isinstance(applied, Stale):
            return False
        return applied.value


def _unreadable_revision(session: Session, revision_id: str) -> str | None:
    """Why a run intent's own recipe revision no longer reads, if it does not."""

    revision = _active_recipe_revision(session, revision_id)
    if revision is None:
        return None
    document = read_row_column(revision, "document")
    if not isinstance(document, Residue):
        return None
    return f"recipe revision {revision_id} is unreadable: {document.note}"

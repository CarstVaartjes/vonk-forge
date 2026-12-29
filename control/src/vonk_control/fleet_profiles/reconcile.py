"""Reconcile for Fleet profiles."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from typing import cast as _typing_cast

from sqlalchemy import func, select, true
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_words import (
    ProfileAction,
    ProfileChildPhase,
    ProfileChildSource,
    ProfileReasonSeverity,
)
from vonk_agent_protocol.lifecycle_vocabulary import (
    LifecycleState,
    WaitOwnerKind,
    WaitReason,
)
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_agent_protocol.reason_codes.runs import SupersedeCode
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.failures.classification import (
    error_code,
    is_definite,
    is_security_failure,
)
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
    FleetProfileApplicationResult,
    FleetProfileChildOperation,
)
from vonk_control.fleet_profile_contract.assessment import FleetProfilePlanStep
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.fleet_profile_contract.switch_state import FleetProfileStepResult
from vonk_control.fleet_profiles import states as fleet_profile_states
from vonk_control.fleet_profiles.assignment_assessment import (
    ImageBasis,
    _assignment_state,
)
from vonk_control.fleet_profiles.continuing_effects import (
    _adopted_application_scope,
    _application_is_current_selection,
    _superseding_intent,
)
from vonk_control.fleet_profiles.contracts import (
    FleetProfileChildPlanBlocked,
    FleetProfileConflict,
    FleetProfilePermissionDenied,
    FleetProfileReviewStale,
    _FleetProfileRecoveryBindingConflict,
)
from vonk_control.fleet_profiles.dependencies import (
    _CHILD_FAILED_STATES,
    _CHILD_PENDING_STATES,
)
from vonk_control.fleet_profiles.error_summary import _normalized_failure_text
from vonk_control.fleet_profiles.persistence import (
    _intended_profile,
    _persisted_profile_plan,
    _persisted_profile_progress,
    _stored_progress,
)
from vonk_control.fleet_profiles.projection_support import _aware
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.evidence import Residue
from vonk_control.lifecycle.fleet_profile import FleetProfileAdapter
from vonk_control.lifecycle.types import Effect as _LifecycleEffect
from vonk_control.lifecycle.types import State as _LifecycleState
from vonk_control.models.fleet import FleetProfileApplication, FleetProfileSelection
from vonk_control.operations.blockers import (
    PHASE_RETRY_CODE,
    BlockingOperation,
    OperationBlocker,
    bound_blockers,
    make_blocker,
)
from vonk_control.optimistic import Applied, Stale, transition
from vonk_control.recipe_operations.errors import RecipeOperationConflict
from vonk_control.reservations.owners import release_dead_owner_reservations
from vonk_control.strict_json import read_stored_model
from vonk_control.waits.persisted import schedule_wait

if TYPE_CHECKING:
    from vonk_control.fleet_profiles.service import FleetProfileService
    from vonk_control.fleet_profiles.service import (
        FleetProfileService as _FleetProfileService,
    )


@dataclass(frozen=True)
class _Done:
    value: bool


@dataclass(frozen=True)
class _Advance:
    operation_id: str


@dataclass(frozen=True)
class _Start:
    application_id: str
    step_index: int
    step: FleetProfilePlanStep
    actor: str


class FleetProfileService:
    def tick(self, application_id: str | None = None) -> bool:
        """Observe one due cancellation, then advance one ordinary work item."""
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        requested_id = application_id
        now = _aware(self._clock())
        with self._sessions.begin() as session:
            released = bool(release_dead_owner_reservations(session, now))
        if self._switch_adapter is None:
            return released
        # A roster repair can remain busy on every tick. Give due accepted
        # loads their turn before maintenance can return or re-arm its backoff.
        pending_admission_observed = (
            self._observe_pending_admissions(now, application_id) or released
        )
        if application_id is None and self._reconcile_selected_roster(now):
            return True
        recovery_deferred = False
        cancellation_observed = self._observe_pending_cancellation(now, application_id)
        recovery = self._automatic_profile_recovery(now, application_id)
        if recovery is not None:
            application_id, actor = recovery
            request_key = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"vonk-forge:profile-cache-recovery:{application_id}",
                )
            )
            try:
                self.retry(
                    application_id,
                    request_key=request_key,
                    actor=actor,
                    automatic_cache_recovery=True,
                )
            except _FleetProfileRecoveryBindingConflict as error:
                caught = error
                preparation_blockers = self._request_recovery_preparations(
                    application_id
                )

                def defer_recovery(session: Session) -> bool:
                    row = session.get(FleetProfileApplication, application_id)
                    if row is not None and self._retry_eligible(session, row):
                        self._park_for_retry(
                            row,
                            _persisted_profile_progress(row),
                            [
                                make_blocker(
                                    ProfileReasonCode.RECOVERY_CACHE_PENDING,
                                    str(caught),
                                ),
                                *preparation_blockers,
                            ],
                            because=caught,
                        )
                        return True
                    return False

                deferred = transition(self._sessions, defer_recovery)
                if isinstance(deferred, Applied) and deferred.value:
                    recovery_deferred = True
                # No replacement intent or unknown-output build was admitted.
                # The existing backoff revisits this receipt after cache repair.
            except (
                UnknownOutcomeError,
                FleetProfileConflict,
                FleetProfilePermissionDenied,
            ) as error:
                caught = error
                preparation_blockers = (
                    self._request_recovery_preparations(application_id)
                    if not is_security_failure(error_code(error))
                    else []
                )

                def defer_failed_recovery(session: Session) -> bool:
                    row = session.get(FleetProfileApplication, application_id)
                    if row is None or not self._lifecycle.retry_pending(row):
                        return False
                    progress = _persisted_profile_progress(row)
                    if _superseding_intent(session, row, progress):
                        self._lifecycle.supersede(
                            row,
                            str(caught),
                            _aware(self._clock()),
                            code=SupersedeCode.SUPERSEDED_BY_INTENT,
                            session=session,
                        )
                    else:
                        self._park_for_retry(
                            row,
                            progress,
                            [
                                make_blocker(
                                    error_code(caught)
                                    or ProfileReasonCode.RETRY_CONFLICT,
                                    str(caught)
                                    or "Profile effect observation is unavailable",
                                ),
                                *preparation_blockers,
                            ],
                            because=caught,
                        )
                    return True

                deferred = transition(self._sessions, defer_failed_recovery)
                if isinstance(deferred, Applied) and deferred.value:
                    recovery_deferred = True
            else:
                return True
        fallback = (
            pending_admission_observed or cancellation_observed or recovery_deferred
        )
        cancellation_state = func.coalesce(
            FleetProfileApplication.progress["cancellation"]["state"].as_string(),
            "",
        )
        admission_pending = func.coalesce(
            FleetProfileApplication.progress["admission_pending"].as_boolean(),
            False,
        )
        with self._sessions() as session:
            eligible = (
                select(FleetProfileApplication)
                .where(
                    FleetProfileApplication.id == requested_id
                    if requested_id is not None
                    else true()
                )
                .where(
                    FleetProfileApplication.state.in_(fleet_profile_states.IN_FLIGHT),
                    cancellation_state.not_in(fleet_profile_states.CANCEL_IN_FLIGHT),
                    admission_pending.is_(False),
                )
            )
            if self._ordinary_cursor is None:
                candidate = session.scalar(
                    eligible.order_by(
                        FleetProfileApplication.updated_at,
                        FleetProfileApplication.id,
                    ).limit(1)
                )
            else:
                candidate = session.scalar(
                    eligible.where(FleetProfileApplication.id > self._ordinary_cursor)
                    .order_by(FleetProfileApplication.id)
                    .limit(1)
                )
                if candidate is None:
                    candidate = session.scalar(
                        eligible.where(
                            FleetProfileApplication.id <= self._ordinary_cursor
                        )
                        .order_by(FleetProfileApplication.id)
                        .limit(1)
                    )
        if candidate is None:
            return fallback
        candidate_id = candidate.id
        self._ordinary_cursor = candidate_id
        prepared = transition(
            self._sessions,
            lambda session: self._prepare_ordinary(session, candidate_id, now),
        )
        if isinstance(prepared, Stale):
            return False
        action = prepared.value
        if isinstance(action, _Advance):
            try:
                child = self._switch_adapter.advance(action.operation_id, session=None)
            except StaleDataError:
                return False
            except (
                FleetProfilePermissionDenied,
                UnknownOutcomeError,
                KeyError,
                RuntimeError,
                ValueError,
            ) as error:
                caught = error
                transition(
                    self._sessions,
                    lambda session: self._record_child_error(
                        session, candidate_id, caught, now
                    ),
                )
                return True
            settled = transition(
                self._sessions,
                lambda session: self._settle_advanced(
                    session, candidate_id, child, now
                ),
            )
            if isinstance(settled, Stale):
                return False
            return self._finish_ordinary(settled.value, fallback=fallback)
        return self._finish_ordinary(action, fallback=fallback)

    def _finish_ordinary(self, action: _Done | _Start, *, fallback: bool) -> bool:
        if isinstance(action, _Done):
            return action.value or fallback
        return self._start_and_record(action)

    def _prepare_ordinary(
        self, session: Session, application_id: str, now: datetime
    ) -> _Done | _Advance | _Start:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        row = session.get(FleetProfileApplication, application_id)
        if row is None or row.state not in fleet_profile_states.IN_FLIGHT:
            return _Done(False)
        plan = _persisted_profile_plan(row)
        stored = _stored_progress(row)
        if isinstance(plan, Residue) or isinstance(stored, Residue):
            # Damaged evidence is retired as unknown, never parked and never
            # failed for a person: the load ends cancelled with its effect
            # unknown (what it issued keeps its own lifecycle and receipts),
            # and the selected profile's reconciliation issues a fresh one.
            damaged = plan if isinstance(plan, Residue) else stored
            assert isinstance(damaged, Residue)
            self._lifecycle.cancelled(
                row,
                "Profile application retired; its persisted evidence could "
                f"not be read ({damaged.kind}), so its effect is unknown",
                now,
                effect=_LifecycleEffect.UNKNOWN,
                session=session,
            )
            return _Done(True)
        progress = stored
        if progress.intended_profile is not None:
            intended = _intended_profile(row, session=session)
            if isinstance(intended, Residue):
                self._defer_on_residue(row, progress, intended, now)
                return _Done(True)
            if progress.residue_since is not None:
                # Its evidence reads again: the residue window is over.
                progress.residue_since = None
                row.progress = progress.model_dump(mode="json")
        if row.next_action_at is not None and _aware(row.next_action_at) > now:
            return _Done(False)
        if (
            progress.cancellation is not None
            and progress.cancellation.state == LifecycleState.OBSERVING
        ):
            # Defensive parity with the SQL exclusion above. Never let a
            # malformed query or dialect quirk monopolize ordinary work.
            return _Done(False)
        selection = session.get(FleetProfileSelection, 1)
        if (
            not _application_is_current_selection(session, row, progress)
            and not _superseding_intent(session, row, progress)
            and (
                row.selection_generation is None
                or selection is None
                or selection.application_id in {None, row.id}
            )
        ):
            self._defer_exact_step(
                row, progress, "Selected intent observation is unavailable", now
            )
            return _Done(True)
        # An accepted row the selection no longer names (nor continues) has
        # lost it for good: the selection only moves forward, so it ends
        # superseded below and the newest request steers.
        if not _application_is_current_selection(session, row, progress):
            self._lifecycle.supersede(
                row,
                "Profile order was replaced by a newer fleet profile load; "
                "issued effects retain their cancellation receipts",
                now,
                code=SupersedeCode.SUPERSEDED_BY_INTENT,
                effect=_LifecycleEffect.UNKNOWN,
                session=session,
            )
            return _Done(True)
        if _superseding_intent(session, row, progress):
            self._lifecycle.supersede(
                row,
                "Profile order was replaced by a changed profile or later "
                "scoped intent; issued effects retain their own cancellation receipts",
                now,
                code=SupersedeCode.SUPERSEDED_BY_INTENT,
                effect=_LifecycleEffect.UNKNOWN,
                session=session,
            )
            return _Done(True)
        if row.current_operation_id:
            return _Advance(row.current_operation_id)
        return self._settle_ordinary(session, row, plan, progress, now, child=None)

    def _settle_advanced(
        self,
        session: Session,
        application_id: str,
        child: FleetProfileChildOperation,
        now: datetime,
    ) -> _Done | _Start:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        row = session.get(FleetProfileApplication, application_id)
        if row is None or row.state not in fleet_profile_states.IN_FLIGHT:
            return _Done(False)
        plan = _persisted_profile_plan(row)
        stored = _stored_progress(row)
        if isinstance(plan, Residue) or isinstance(stored, Residue):
            return _Done(False)
        return self._settle_ordinary(session, row, plan, stored, now, child=child)

    def _settle_ordinary(
        self,
        session: Session,
        row: FleetProfileApplication,
        plan: FleetProfilePreview,
        progress: FleetProfileApplicationProgress,
        now: datetime,
        *,
        child: FleetProfileChildOperation | None,
    ) -> _Done | _Start:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        steps = plan.steps
        if child is not None:
            # The adapter may have checkpointed its child in this same
            # row/transaction. Read that receipt before mirroring progress.
            progress = _persisted_profile_progress(row)
            progress_data = progress.model_dump(mode="json")
            if child.progress is not None:
                progress_data["child_progress"] = child.progress.model_dump(mode="json")
            if child.state in _CHILD_PENDING_STATES:
                # A live child that keeps retrying a phase is a stall the
                # application names, with its cause, until the child moves.
                held = [
                    item for item in progress.blockers if item.code == PHASE_RETRY_CODE
                ]
                if child.stalls != held:
                    progress_data["blockers"] = [
                        item.model_dump(mode="json")
                        for item in bound_blockers(
                            [
                                *(
                                    item
                                    for item in progress.blockers
                                    if item.code != PHASE_RETRY_CODE
                                ),
                                *child.stalls,
                            ]
                        )
                    ]
                # The load names what its child waits for, stalled or
                # not, and nothing once the child moves on.
                reason = (child.status_reason or "")[:512] or None
                if row.status_reason != reason:
                    row.status_reason = reason
            if progress_data != progress.model_dump(mode="json"):
                progress = read_stored_model(
                    FleetProfileApplicationProgress,
                    canonical_message(progress_data),
                    strict=True,
                    from_json=True,
                )
                row.progress = progress.model_dump(mode="json")
            if child.state in _CHILD_PENDING_STATES:
                pending = progress.switch_adapter
                dependencies = (
                    [
                        make_blocker(
                            WaitReason.RECEIPT_MISSING,
                            child.status_reason
                            or "Waiting for the exact Run/Switch child receipt",
                            severity=ProfileReasonSeverity.INFO.value,
                        ).model_copy(
                            update={
                                "operation": BlockingOperation(
                                    id=item.operation_id,
                                    kind=WaitOwnerKind.RUN_SWITCH.value,
                                )
                            }
                        )
                        for item in pending.pending_children
                    ]
                    if pending is not None
                    else []
                )
                child_wait = child.wait
                schedule_wait(
                    row,
                    FleetProfileAdapter.next_retry(row.id, 1, now),
                    now=now,
                    reason=child_wait.reason
                    if child_wait is not None
                    else WaitReason.RECEIPT_MISSING
                    if dependencies and not progress.blockers
                    else None,
                    blockers=list(child_wait.blockers)
                    if child_wait is not None
                    else list(progress.blockers) or dependencies or None,
                    deadline=child_wait.dependency_deadline
                    if child_wait is not None
                    else None,
                )
                row.progress = progress.model_dump(mode="json")
                row.updated_at = now
                if (
                    row.state == LifecycleState.RUNNING.value
                    and not session.is_modified(row)
                ):
                    return _Done(False)
                self._lifecycle.project(
                    row, now, state=_LifecycleState.RUNNING, session=session
                )
                return _Done(True)
            if child.state in _CHILD_FAILED_STATES:
                # The load follows its child: a child that ended is not a wait
                # for a person (none exists), it is a definite end.
                self._lifecycle.fail(
                    row,
                    child.status_reason
                    or f"Profile step {row.current_step + 1} ended in {child.state}",
                    now,
                    session=session,
                )
                return _Done(True)
            if child.state != LifecycleState.SUCCEEDED.value:
                self._lifecycle.fail(
                    row,
                    f"Profile step {row.current_step + 1} returned unsupported "
                    f"state {child.state}",
                    now,
                    session=session,
                )
                return _Done(True)
            # This worker dispatches reviewed switch steps only. Preserve
            # the exact native receipt under its immutable plan index.
            progress.step_results[str(row.current_step)] = FleetProfileStepResult(
                operation_id=child.id,
                kind=ProfileAction.SWITCH.value,
                result=child.result,
            )
            schedule_wait(row, None)
            row.progress = progress.model_dump(mode="json")
            row.current_operation_id = None
            row.current_step += 1
        if row.current_step >= len(steps):
            waiting_for_adopted = False
            for effect in plan.effects.adopted:
                owner = session.get(FleetProfileApplication, effect.application_id)
                if owner is None or owner.plan_digest != effect.plan_digest:
                    self._lifecycle.fail(
                        row,
                        "Continuing assignment evidence is unavailable; exact effects will be reconciled",
                        now,
                        session=session,
                    )
                    return _Done(True)
                owner_plan = _persisted_profile_plan(owner)
                if isinstance(owner_plan, Residue):
                    self._lifecycle.fail(
                        row,
                        "Continuing assignment evidence is unreadable; exact effects will be reconciled",
                        now,
                        session=session,
                    )
                    return _Done(True)
                if owner.state in job_states.words(
                    LifecycleState.FAILED,
                    LifecycleState.CANCELLED,
                    LifecycleState.SUPERSEDED,
                ):
                    self._lifecycle.fail(
                        row,
                        owner.status_reason
                        or "A continuing assignment ended before the selected profile converged",
                        now,
                        session=session,
                    )
                    return _Done(True)
                owner_pending = False
                owner_progress = _persisted_profile_progress(owner)
                document = owner_progress.switch_adapter
                for stop in effect.stops:
                    completed = (
                        None
                        if document is None
                        else next(
                            (
                                candidate
                                for candidate in document.children
                                if candidate.queue_index == stop.queue_index
                                and (
                                    stop.operation_id
                                    in (
                                        candidate.operation_id,
                                        candidate.original_operation_id,
                                    )
                                )
                                and candidate.kind == ProfileChildPhase.STOP.value
                            ),
                            None,
                        )
                    )
                    if completed is None or not completed.stop_succeeded(
                        stop.effect.run_id
                    ):
                        owner_pending = True
                expected_images = {
                    item.assignment_id: item.runtime_image
                    for item in owner_plan.preparation_decisions
                }
                assignments = [
                    item
                    for item in plan.resolved_assignments
                    if item.id in effect.assignment_ids
                ]
                owner_pending |= owner.state != LifecycleState.SUCCEEDED or any(
                    _assignment_state(
                        session,
                        item,
                        image=expected_images.get(item.id, ImageBasis.LOADED),
                    ).current_state
                    != item.desired_state
                    for item in assignments
                )
                if owner_pending and owner.state == LifecycleState.SUCCEEDED:
                    # A terminal executor cannot produce missing evidence or
                    # restore effects a later load changed. Review the current
                    # intent again instead of polling the completed plan.
                    self._replan_admitted(
                        row,
                        FleetProfileReviewStale(
                            f"Completed continuing load {owner.id} no longer "
                            "proves its Stop receipts or desired assignment state"
                        ),
                        now,
                    )
                    return _Done(True)
                waiting_for_adopted |= owner_pending
            if waiting_for_adopted:
                schedule_wait(row, FleetProfileAdapter.next_retry(row.id, 1, now))
                # A recorded wait is never silent: a whole stall window
                # without movement shows it stalled.
                adopted = plan.effects.adopted
                progress.blockers = [
                    make_blocker(
                        ProfileReasonCode.CONTINUING_ASSIGNMENTS_PENDING,
                        "Waiting for load "
                        + ", ".join(sorted({e.application_id for e in adopted}))
                        + " to finish the assignments this load continues",
                        node_ids=(n for e in adopted for n in e.node_ids),
                    )
                ]
                row.progress = progress.model_dump(mode="json")
                row.status_reason = "Waiting for exact continuing assignments to finish under the selected profile"
                row.updated_at = now
                return _Done(True)
            continuing_scope = _adopted_application_scope(session, row)
            self._lifecycle.succeed(row, now, reason=None, session=session)
            progress = read_stored_model(
                FleetProfileApplicationProgress,
                canonical_message(
                    {
                        **progress.model_dump(mode="json"),
                        "blockers": [],
                        "completed_steps": len(steps),
                        "total_steps": len(steps),
                        "current_label": (
                            "Continuing assignments completed; changed sibling assignments were superseded"
                            if continuing_scope is not None
                            else progress.current_label
                        ),
                    }
                ),
                strict=True,
                from_json=True,
            )
            row.progress = progress.model_dump(mode="json")
            row.result = FleetProfileApplicationResult(
                changed=bool(steps), completed_steps=len(steps)
            ).model_dump(mode="json")
            row.updated_at = now
            return _Done(True)
        raw_step = steps[row.current_step]
        self._lifecycle.project(
            row, now, state=_LifecycleState.RUNNING, session=session
        )
        progress = read_stored_model(
            FleetProfileApplicationProgress,
            canonical_message(
                {
                    **progress.model_dump(mode="json"),
                    "completed_steps": row.current_step,
                    "total_steps": len(steps),
                    "current_label": raw_step.label,
                }
            ),
            strict=True,
            from_json=True,
        )
        row.progress = progress.model_dump(mode="json")
        row.updated_at = now
        return _Start(row.id, row.current_step, raw_step, row.actor)

    def _record_child_error(
        self,
        session: Session,
        application_id: str,
        error: BaseException,
        now: datetime,
    ) -> bool:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        row = session.get(FleetProfileApplication, application_id)
        if row is None or row.state not in fleet_profile_states.IN_FLIGHT:
            return False
        if isinstance(error, FleetProfilePermissionDenied):
            self._defer_exact_step(
                row,
                _persisted_profile_progress(row),
                str(error),
                now,
                code=ProfileReasonCode.SWITCH_AUTHORITY_UNAVAILABLE,
            )
            return True
        if isinstance(error, UnknownOutcomeError):
            progress = _persisted_profile_progress(row)
            if _plan_no_longer_holds(error, progress):
                self._replan_admitted(row, error, now)
            else:
                self._defer_exact_step(
                    row,
                    progress,
                    str(error),
                    now,
                    blockers=self._child_storage_wait(error, row.profile_id),
                    ending=_ending(error) if is_definite(error) else (),
                )
            return True
        self._defer_exact_step(
            row,
            _persisted_profile_progress(row),
            str(error) or "Child observation is unavailable",
            now,
        )
        return True

    def _start_and_record(self, start: _Start) -> bool:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        try:
            started = self._start_step(
                start.application_id,
                start.step_index,
                start.step,
                actor=start.actor,
            )
        except (
            UnknownOutcomeError,
            KeyError,
            RecipeOperationConflict,
            FleetProfileChildPlanBlocked,
            FleetProfileConflict,
            FleetProfilePermissionDenied,
            RuntimeError,
            ValueError,
        ) as error:
            caught = error

            def record_failure(session: Session) -> bool:
                failed = session.get(FleetProfileApplication, start.application_id)
                if (
                    failed is not None
                    and failed.state in fleet_profile_states.IN_FLIGHT
                ):
                    try:
                        cancellation = _persisted_profile_progress(failed).cancellation
                    except FleetProfileConflict:
                        cancellation = None
                    if cancellation is not None:
                        # Cancellation can win while the stable child request is
                        # outside the parent transaction. Keep the durable cancel
                        # intent and let the next worker pass reconcile whether
                        # the child was issued; a start error cannot resurrect or
                        # fail that request on its behalf.
                        failed.status_reason = (
                            "Cancellation is reconciling the profile child: "
                            + (str(caught)[:360] or "child start was interrupted")
                        )[:512]
                    elif isinstance(
                        caught, FleetProfilePermissionDenied | UnknownOutcomeError
                    ):
                        failed_progress = _persisted_profile_progress(failed)
                        if _superseding_intent(session, failed, failed_progress):
                            self._lifecycle.supersede(
                                failed,
                                "A newer accepted intent owns the effects",
                                _aware(self._clock()),
                                code=SupersedeCode.SUPERSEDED_BY_INTENT,
                                session=session,
                            )
                        elif _plan_no_longer_holds(caught, failed_progress):
                            self._replan_admitted(failed, caught, _aware(self._clock()))
                        else:
                            self._defer_exact_step(
                                failed,
                                failed_progress,
                                str(caught),
                                _aware(self._clock()),
                                code=ProfileReasonCode.SWITCH_AUTHORITY_UNAVAILABLE
                                if isinstance(caught, FleetProfilePermissionDenied)
                                else ProfileReasonCode.RETRY_CONFLICT,
                                blockers=self._child_storage_wait(
                                    caught, failed.profile_id
                                ),
                                ending=_ending(caught) if is_definite(caught) else (),
                            )
                    elif isinstance(caught, FleetProfileReviewStale):
                        self._defer_exact_step(
                            failed,
                            _persisted_profile_progress(failed),
                            str(caught),
                            _aware(self._clock()),
                        )
                    else:
                        self._defer_exact_step(
                            failed,
                            _persisted_profile_progress(failed),
                            str(caught) or "Profile child observation is unavailable",
                            _aware(self._clock()),
                        )
                    failed.updated_at = _aware(self._clock())
                return True

            transition(self._sessions, record_failure)
            return True
        if isinstance(started, Residue):
            return self._step_unissued(start.application_id, started)
        operation_id, synchronous, child = started

        def record_started(session: Session) -> bool:
            current = session.get(FleetProfileApplication, start.application_id)
            if current is None or current.state not in fleet_profile_states.IN_FLIGHT:
                return True
            try:
                current_progress = _persisted_profile_progress(current)
                schedule_wait(current, None)
                progress_data = current_progress.model_dump(mode="json")
                if synchronous:
                    current.current_step += 1
                    progress_data["completed_steps"] = current.current_step
                else:
                    current.current_operation_id = operation_id
                    progress_data["child_source"] = (
                        ProfileChildSource.SWITCH_ADAPTER.value
                    )
                    if (
                        isinstance(child, FleetProfileChildOperation)
                        and child.progress is not None
                    ):
                        progress_data["child_progress"] = child.progress.model_dump(
                            mode="json"
                        )
                current.progress = read_stored_model(
                    FleetProfileApplicationProgress,
                    canonical_message(progress_data),
                    strict=True,
                    from_json=True,
                ).model_dump(mode="json")
            except FleetProfileConflict as error:
                self._lifecycle.fail(
                    current, str(error), _aware(self._clock()), session=session
                )
            current.updated_at = _aware(self._clock())
            return True

        transition(self._sessions, record_started)
        return True


def _plan_no_longer_holds(
    error: BaseException, progress: FleetProfileApplicationProgress
) -> bool:
    """The present refuses the accepted plan, and does so deterministically.

    ``SCOPE_CHANGED`` says the exact step's accepted plan no longer matches
    the present.  The refusal is shown deterministic when the previous
    attempt of the same step was refused the same way: the same inputs gave
    the same answer, so no wait changes it and only a fresh plan can move the
    load on.  A first refusal waits one attempt, as any other unknown does,
    so a present that is still settling (a claim handed over meanwhile) is
    observed again rather than planned around.
    """

    if not (
        isinstance(error, UnknownOutcomeError)
        and error.typed_reason == WaitReason.SCOPE_CHANGED
    ):
        return False
    refusal = _normalized_failure_text(error)
    return any(
        item.code == ProfileReasonCode.RETRY_CONFLICT
        and _normalized_failure_text(item.detail) == refusal
        for item in progress.blockers
    )


def _ending(error: BaseException) -> tuple[OperationBlocker, ...]:
    """The blockers no wait clears that a definite blocked profile child names."""

    return error.ending if isinstance(error, FleetProfileChildPlanBlocked) else ()

"""Pending application for Fleet profiles."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import cast as _typing_cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import ProfileReasonSeverity
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
)
from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_control.admission_locking import ConstraintReplay, admitting
from vonk_control.categorized_errors import MissingRecord
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
    FleetProfileIntendedConfiguration,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileScope
from vonk_control.fleet_profile_contract.review import (
    FleetProfileApplicationView,
    FleetProfilePreview,
)
from vonk_control.fleet_profile_contract.vocabulary import FleetProfileOperationKind
from vonk_control.fleet_profiles.assessment_support import (
    _preview_blockers,
    _progress_with_blockers,
    _relief_blocker,
    _storage_wait_of_preview,
)
from vonk_control.fleet_profiles.contracts import (
    FleetProfileAdmissionEffectBusy,
    FleetProfileInvalid,
    FleetProfileStalePlanConflict,
    _SelectedProfileSnapshot,
)
from vonk_control.fleet_profiles.dependencies import (
    _INSTALLATION_POLICY_ADAPTER,
    _LOGGER,
)
from vonk_control.fleet_profiles.persistence import (
    _intended_profile,
    _next_profile_acceptance_time,
    _owns_pending_admission,
    _persisted_profile_progress,
)
from vonk_control.fleet_profiles.projection_support import (
    _aware,
    _digest,
    _saved_since_review,
)
from vonk_control.lifecycle.evidence import Residue
from vonk_control.lifecycle.fleet_profile import FleetProfileAdapter
from vonk_control.lifecycle.fleet_profile_state import (
    AdmissionState,
    transition_application,
)
from vonk_control.lifecycle.types import State as _LifecycleState
from vonk_control.models.fleet import FleetProfile, FleetProfileApplication
from vonk_control.operations.blockers import OperationBlocker, make_blocker
from vonk_control.optimistic import Applied, Stale, transition
from vonk_control.settings import (
    PROFILE_STALL_WINDOW_SECONDS,
    STORAGE_ADMISSION_RETRY_SECONDS,
)
from vonk_control.storage_demands import (
    STORAGE_EVICTION_TIMED_OUT,
    STORAGE_INSUFFICIENT,
    STORAGE_WAIT_CODES,
    StorageRelief,
)
from vonk_control.waits.persisted import schedule_wait
from vonk_control.waits.stall_window import Verdict, progress_verdict

if TYPE_CHECKING:
    from vonk_control.fleet_profiles.service import FleetProfileService
    from vonk_control.fleet_profiles.service import (
        FleetProfileService as _FleetProfileService,
    )


class FleetProfileService:
    def _matching_application(
        self,
        row: FleetProfileApplication,
        *,
        session: Session,
        profile_id: str,
        reviewed_digest: str | None,
        actor: str,
        retry_of_application_id: str | None = None,
    ) -> FleetProfileApplicationView:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        progress = _persisted_profile_progress(row)
        intended = _intended_profile(row, session=session)
        if (
            row.profile_id != profile_id
            or row.actor != actor
            or progress.retry_of_application_id != retry_of_application_id
            or (
                reviewed_digest is not None
                and not isinstance(intended, Residue)
                and intended.reviewed_plan_digest != reviewed_digest
            )
        ):
            raise FleetProfileInvalid(
                "Fleet profile request key was reused for another plan",
                reason=InvalidRequestReason.CONFLICT,
            )
        return self._application_view(row)

    def _load_replay(
        self,
        profile_id: str,
        *,
        request_key: str,
        actor: str,
    ) -> FleetProfileApplicationView | None:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        with self._sessions.begin() as session:
            self._authorize(session, actor)
            existing = session.scalar(
                select(FleetProfileApplication).where(
                    FleetProfileApplication.request_key == request_key
                )
            )
            return (
                self._matching_application(
                    existing,
                    session=session,
                    profile_id=profile_id,
                    reviewed_digest=None,
                    actor=actor,
                )
                if existing is not None
                else None
            )

    def _create_pending_application(
        self,
        preview: FleetProfilePreview,
        *,
        request_key: str,
        actor: str,
        operation_kind: FleetProfileOperationKind,
        select_profile: bool = False,
        selection_precondition: _SelectedProfileSnapshot | None = None,
    ) -> FleetProfileApplicationView:
        """Persist reviewed intent before admission locks are reacquired.

        The row owns no workload ordinal, reservation, or child effect until
        the normal admission transaction binds it.  This lets the reconciler
        retry after a transient owner clears without holding a SQL lock or
        asking the operator to resubmit the same reviewed request.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        now = _aware(self._clock())
        application_id = str(uuid.uuid4())
        # The application identity is unique even while admission is parked.
        # Bind that execution identity before the first durable insert so two
        # concurrent reviewed loads cannot collide on the unique plan digest,
        # and so the receipt cannot change identity after a caller observes it.
        pending_plan_digest = _digest(
            {
                "schema_version": 2,
                "reconciliation_digest": preview.plan_digest,
                "retry_of_application_id": None,
                "request_key": request_key,
            }
        )
        pending_preview = preview.model_copy(
            update={"plan_digest": pending_plan_digest}
        )
        try:
            with admitting(), self._sessions.begin() as session:
                # A selection precondition binds maintenance to existing accepted
                # intent; a new user request must still be authorized now.
                if selection_precondition is None:
                    self._authorize(session, actor)
                existing = session.scalar(
                    select(FleetProfileApplication).where(
                        FleetProfileApplication.request_key == request_key
                    )
                )
                if existing is not None:
                    return self._matching_application(
                        existing,
                        session=session,
                        profile_id=preview.profile_id,
                        reviewed_digest=preview.plan_digest,
                        actor=actor,
                    )
                profile = session.get(FleetProfile, preview.profile_id)
                if profile is None:
                    raise MissingRecord(
                        preview.profile_id, reason=InvalidRequestReason.NOT_FOUND
                    )
                if selection_precondition is None:
                    if _saved_since_review(preview.profile_revision, profile.revision):
                        raise FleetProfileStalePlanConflict(
                            "Fleet profile changed before its admission intent was persisted"
                        )
                    installation_policy = _INSTALLATION_POLICY_ADAPTER.validate_python(
                        profile.installation_policy, strict=True
                    )
                else:
                    current = self._selected_profile_snapshot(session)
                    if (
                        not select_profile
                        or current is None
                        or isinstance(current, Residue)
                        or current.generation != selection_precondition.generation
                        or current.application_id
                        != selection_precondition.application_id
                        or current.roster_digest != selection_precondition.roster_digest
                        or selection_precondition.profile_id != preview.profile_id
                        or preview.profile_digest
                        != selection_precondition.intended.profile_digest
                        or preview.profile_revision
                        != selection_precondition.profile_revision
                    ):
                        raise FleetProfileStalePlanConflict(
                            "Selected profile or fleet membership changed during reconciliation"
                        )
                    installation_policy = (
                        selection_precondition.intended.installation_policy
                    )
                intended = FleetProfileIntendedConfiguration(
                    profile_digest=preview.profile_digest,
                    reviewed_plan_digest=preview.plan_digest,
                    reviewed_application_id=application_id,
                    installation_policy=installation_policy,
                    scope=FleetProfileScope(node_ids=list(preview.scope.node_ids)),
                    assignments=list(preview.resolved_assignments),
                )
                created_at = _next_profile_acceptance_time(session, now)
                next_retry = FleetProfileAdapter.next_retry(application_id, 1, now)
                row = FleetProfileAdapter.new_application(
                    id=application_id,
                    request_key=request_key,
                    profile_id=preview.profile_id,
                    profile_digest=preview.profile_digest,
                    plan_digest=pending_plan_digest,
                    # Keep the short synchronous admission attempt visible as a
                    # normal queued application.  If it cannot bind, the defer
                    # path records the next automatic attempt before returning.
                    state=LifecycleState.QUEUED.value,
                    plan=pending_preview.model_dump(mode="json"),
                    selection_generation=(
                        selection_precondition.generation
                        if selection_precondition is not None
                        else None
                    ),
                    current_step=0,
                    current_operation_id=None,
                    next_action_at=next_retry,
                    admission_state=AdmissionState.PENDING,
                    progress=FleetProfileApplicationProgress(
                        operation_kind=operation_kind,
                        admission_pending=True,
                        admission_attempt=0,
                        intended_profile=intended,
                        completed_steps=0,
                        total_steps=len(preview.steps),
                    ).model_dump(mode="json"),
                    result=None,
                    status_reason=(
                        "Profile admission is busy; reviewed intent was accepted and "
                        f"will retry automatically after {next_retry.isoformat()}."
                    )[:512],
                    actor=actor,
                    created_at=created_at,
                    updated_at=now,
                )
                session.add(row)
                session.flush()
                # Pending applications are not authority. In particular, keeping
                # the prior selection in place makes failed admission cleanup FK-safe.
                return self._application_view(row)
        except ConstraintReplay:
            # The unique request key arbitrated two concurrent submissions of
            # one request: the loser replays the winner's committed receipt.
            with self._sessions.begin() as session:
                winner = session.scalar(
                    select(FleetProfileApplication).where(
                        FleetProfileApplication.request_key == request_key
                    )
                )
                if winner is None:
                    raise
                return self._matching_application(
                    winner,
                    session=session,
                    profile_id=preview.profile_id,
                    reviewed_digest=preview.plan_digest,
                    actor=actor,
                )

    def _wait_for_conditions(
        self,
        application_id: str,
        preview: FleetProfilePreview,
        actor: str,
        *,
        replan_on_stall: bool = True,
    ) -> FleetProfileApplicationView:
        """A load whose plan current conditions block waits, naming them.

        It asks for the preparation it is missing and is admitted once nothing
        blocks it any more.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        blockers = _preview_blockers(preview) + self._request_preparations(
            preview, actor=actor, application_id=application_id
        )
        return self._defer_pending_application(
            application_id,
            "Waiting for current Fleet conditions: "
            + "; ".join(item.code for item in blockers[:8])
            + ".",
            blockers=blockers,
            storage=_storage_wait_of_preview(preview),
            wait_for_space=True,
            replan_on_stall=replan_on_stall,
        )

    def _defer_pending_application(
        self,
        application_id: str,
        reason: str,
        *,
        retry_delay: timedelta | None = None,
        blockers: Sequence[OperationBlocker] | None = None,
        code: str = ProfileReasonCode.ADMISSION_BUSY,
        storage: FleetProfileAdmissionEffectBusy | None = None,
        wait_for_space: bool = False,
        replan_on_stall: bool = True,
    ) -> FleetProfileApplicationView:
        """Record bounded retry state after a nonblocking admission refusal.

        Only a fresh post-demand collector answer that it cannot free the
        shortfall ends the wait with evidence. A stall without that evidence
        starts a new window and asks the admission observer to re-plan once
        against current inventory instead of ending the request.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        now = _aware(self._clock())
        relieved: list[tuple[str, StorageRelief, int]] = []
        planned_blockers: Sequence[OperationBlocker] | None = blockers
        planned_retry_delay = retry_delay
        if storage is not None:
            with self._sessions() as session:
                row = session.get(FleetProfileApplication, application_id)
                profile_id = row.profile_id if row is not None else application_id
            for node_id, missing, needed in storage.shortfalls:
                found = self._ask_storage_relief(node_id, missing, profile_id)
                if found is not None:
                    relieved.append((node_id, found, needed))
            if relieved:
                relief_blockers = [
                    _relief_blocker(node_id, item, needed)
                    for node_id, item, needed in relieved
                ]
                if planned_blockers is None or not wait_for_space:
                    planned_blockers = relief_blockers
                else:
                    # The plan's other blockers stay; the disk ones are replaced
                    # by what the collector just said about them.
                    planned_blockers = [
                        item
                        for item in planned_blockers
                        if item.code not in STORAGE_WAIT_CODES
                    ] + relief_blockers
            planned_retry_delay = timedelta(seconds=STORAGE_ADMISSION_RETRY_SECONDS)

        def defer(session: Session) -> FleetProfileApplicationView:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )
            progress = _persisted_profile_progress(row)
            if not _owns_pending_admission(row, progress):
                return self._application_view(row)
            current_blockers: list[OperationBlocker] = (
                list(planned_blockers) if planned_blockers is not None else []
            )
            if self._end_definite_wait(row, current_blockers, session):
                return self._application_view(row)
            effective_retry_delay = planned_retry_delay
            storage_wait_since = None
            if storage is not None:
                since = _aware(progress.storage_wait_since or now)
                previous = {
                    node: item.storage
                    for item in progress.blockers
                    if item.storage is not None
                    for node in item.node_ids
                }
                # Status changes, retry counts and fresh identical inventory are
                # not progress. Only a smaller measured byte deficit is.
                if any(
                    item.storage is not None
                    and (before := previous.get(node)) is not None
                    and item.storage.required_free_bytes - item.storage.available_bytes
                    < before.required_free_bytes - before.available_bytes
                    for item in current_blockers
                    for node in item.node_ids
                ):
                    since = now
                exhausted = [
                    _relief_blocker(node_id, item, needed)
                    for node_id, item, needed in relieved
                    if item.code == STORAGE_INSUFFICIENT
                    and not item.paused
                    and item.inventory_observed_at is not None
                    and since < _aware(item.inventory_observed_at) <= now
                ]
                storage_replan: list[OperationBlocker] = []
                if (
                    not exhausted
                    and progress_verdict(
                        started_at=since,
                        progressed_at=None,
                        window=timedelta(seconds=PROFILE_STALL_WINDOW_SECONDS),
                        now=now,
                    )
                    is Verdict.STALLED
                ):
                    timed_out = [
                        item.model_copy(
                            update={
                                "code": STORAGE_EVICTION_TIMED_OUT,
                                "detail": (
                                    f"Storage reclamation made no measured progress for "
                                    f"{PROFILE_STALL_WINDOW_SECONDS}s. {item.detail}"
                                )[:512],
                            }
                        )
                        for item in current_blockers
                        if item.code in STORAGE_WAIT_CODES
                    ] or [
                        make_blocker(
                            STORAGE_EVICTION_TIMED_OUT,
                            "Storage reclamation could not obtain fresh evidence "
                            f"within {PROFILE_STALL_WINDOW_SECONDS}s; the Controller "
                            "will re-plan against current inventory.",
                        )
                    ]
                    # A new window starts with the fresh re-plan (or with the
                    # fresh review that is already this answer).
                    since = now
                    if replan_on_stall:
                        storage_replan = timed_out
                        effective_retry_delay = timedelta(0)
                storage_wait_since = since.isoformat()
                if exhausted:
                    exhausted_progress = _progress_with_blockers(
                        progress,
                        [
                            *exhausted,
                            *(
                                item
                                for item in current_blockers
                                if item.code not in STORAGE_WAIT_CODES
                            ),
                        ],
                        storage_wait_since=storage_wait_since,
                    )
                    schedule_wait(row, None)
                    transition_application(
                        row,
                        exhausted_progress,
                        state=LifecycleState.QUEUED.value,
                        admission=AdmissionState.NONE,
                    )
                    self._lifecycle.fail(row, exhausted[0].detail, now, session=session)
                    return self._application_view(row)
                if storage_replan:
                    current_blockers = [
                        *storage_replan,
                        *(
                            item
                            for item in current_blockers
                            if item.code not in STORAGE_WAIT_CODES
                        ),
                    ]
            attempt = progress.admission_attempt + 1
            next_retry = (
                FleetProfileAdapter.next_retry(application_id, attempt, now)
                if effective_retry_delay is None
                else now + effective_retry_delay
            )
            wait_blockers = (
                current_blockers
                if planned_blockers is not None or current_blockers
                else [make_blocker(code, reason)]
            )
            schedule_wait(row, next_retry)
            waiting_progress = _progress_with_blockers(
                progress,
                wait_blockers,
                admission_attempt=attempt,
                storage_wait_since=storage_wait_since,
            )
            transition_application(
                row,
                waiting_progress,
                state=LifecycleState.QUEUED.value,
                admission=AdmissionState.PENDING,
            )
            if {(item.code, tuple(item.node_ids)) for item in wait_blockers} != {
                (item.code, tuple(item.node_ids)) for item in progress.blockers
            }:
                _LOGGER.log(
                    logging.WARNING
                    if any(
                        item.severity == ProfileReasonSeverity.ERROR.value
                        for item in wait_blockers
                    )
                    else logging.INFO,
                    "profile application %s is waiting to be admitted: %s; "
                    "next attempt %s",
                    application_id,
                    "; ".join(
                        f"{item.code}: {item.detail}" for item in wait_blockers[:4]
                    ),
                    next_retry.isoformat(),
                )
            # Admission retries itself at ``next_action_at``; no operator
            # action is required, so the row stays queued with its next due time.
            self._lifecycle.project(
                row,
                now,
                state=_LifecycleState.QUEUED,
                reason=f"{reason} Next attempt: {next_retry.isoformat()}.",
                session=session,
            )
            session.flush()
            return self._application_view(row)

        deferred = transition(self._sessions, defer)
        if isinstance(deferred, Applied):
            return deferred.value
        with self._sessions() as session:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )
            return self._application_view(row)

    def _discard_pending_application(self, application_id: str) -> None:
        """Delete only a still-owned pending receipt after submitter failure."""
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        def discard(session: Session) -> None:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                return
            progress = _persisted_profile_progress(row)
            if _owns_pending_admission(row, progress):
                session.delete(row)

        discarded = transition(self._sessions, discard)
        if isinstance(discarded, Stale):
            return

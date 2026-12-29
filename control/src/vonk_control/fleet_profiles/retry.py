"""Recovery attempts for Fleet profiles."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from contextlib import suppress
from typing import TYPE_CHECKING
from typing import cast as _typing_cast

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, object_session

from vonk_agent_protocol.agent_words import (
    Disposition,
    ProfileOperationKind,
    ProfileReasonSeverity,
)
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_agent_protocol.reason_codes.runs import SupersedeCode
from vonk_control.admission_locking import ConstraintReplan, patient_admission
from vonk_control.categorized_errors import MissingRecord
from vonk_control.evidence_repeats import load_subject, note_repeat, note_success
from vonk_control.failures.classification import disposition, error_detail
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
)
from vonk_control.fleet_profile_contract.review import FleetProfileApplicationView
from vonk_control.fleet_profiles import states as fleet_profile_states
from vonk_control.fleet_profiles.assessment_support import (
    _preview_blockers,
    _progress_with_blockers,
    _require_recovery_preparations,
)
from vonk_control.fleet_profiles.continuing_effects import _adopted_application_scope
from vonk_control.fleet_profiles.contracts import (
    FleetProfileAdmissionDefect,
    FleetProfileConflict,
    FleetProfileInvalid,
    FleetProfileReviewStale,
    _FleetProfileSupersededIntentConflict,
)
from vonk_control.fleet_profiles.dependencies import _CHILD_PENDING_STATES, _LOGGER
from vonk_control.fleet_profiles.persistence import (
    _application_order_key,
    _newer_profile_intent_overlaps,
    _persisted_profile_progress,
    _reviewed_profile_plan,
)
from vonk_control.fleet_profiles.projection_support import _aware
from vonk_control.fleet_profiles.recovery import _stale_plan_signature
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    retire_as_unknown,
)
from vonk_control.lifecycle.fleet_profile import FleetProfileAdapter
from vonk_control.models.fleet import FleetProfileApplication, FleetProfileSelection
from vonk_control.operations.blockers import (
    OperationBlocker,
    bound_blockers,
    make_blocker,
)
from vonk_control.optimistic import Applied, transition
from vonk_control.waits.persisted import schedule_wait

if TYPE_CHECKING:
    from vonk_control.fleet_profiles.service import FleetProfileService
    from vonk_control.fleet_profiles.service import (
        FleetProfileService as _FleetProfileService,
    )


class FleetProfileService:
    def _park_for_retry(
        self,
        row: FleetProfileApplication,
        progress: FleetProfileApplicationProgress,
        blockers: Sequence[OperationBlocker],
        *,
        because: BaseException | None = None,
    ) -> None:
        """Record why a backing-off load waits and when it is checked again.

        ``because`` records the observation failure. Its taxonomy cannot
        override the accepted identity.

        The load is not failed: it keeps its accepted intent, its last failure
        stays its reason, and the Controller retries it when conditions change.
        Its blockers replace the previous list, and one log line names a change of
        reason (not every retry).  A load that is not backing off (it ended, or a
        person retries a failed one) is left as it is.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        del because
        session = object_session(row)
        assert session is not None
        if not self._lifecycle.retry_pending(row):
            return
        if self._end_definite_wait(row, blockers, session):
            return
        now = _aware(self._clock())
        due = FleetProfileAdapter.next_retry(row.id, progress.attempt, now)
        schedule_wait(row, due, now=now, blockers=list(blockers) or None)
        blockers = bound_blockers(blockers)
        row.progress = _progress_with_blockers(
            progress,
            blockers,
            attempt=progress.attempt + 1,
        ).model_dump(mode="json")
        row.updated_at = now
        previous = {(item.code, tuple(item.node_ids)) for item in progress.blockers}
        if previous != {(item.code, tuple(item.node_ids)) for item in blockers}:
            _LOGGER.log(
                logging.WARNING
                if any(
                    item.severity == ProfileReasonSeverity.ERROR.value
                    for item in blockers
                )
                else logging.INFO,
                "profile application %s is waiting: %s; next attempt %s",
                row.id,
                "; ".join(f"{item.code}: {item.detail}" for item in blockers[:4])
                or "current Fleet conditions",
                due.isoformat(),
            )

    def _decline_retry(
        self,
        parent: FleetProfileApplication,
        code: str,
        detail: str,
        blockers: Sequence[OperationBlocker] = (),
    ) -> FleetProfileApplicationView:
        """A recovery that cannot be started now is an unknown, never a refusal.

        The receipt keeps its accepted intent.  A backing-off load that is still
        the current recoverable intent keeps backing off: its blockers and next
        attempt are visible and the Controller looks again with bounded backoff.
        Once it is not (a newer intent or another fleet owns the scope) its wait
        ends: superseded, or failed with the typed reason; the selected profile's
        own reconciliation, or a new load, issues the replacement.  A failed load
        a person asked to retry keeps its end (the decline is recorded as an
        unknown).  The caller gets the receipt either way.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        retire_as_unknown(
            "profile-retry", str(parent.id), BookkeepingReason.EVIDENCE_MISMATCH, detail
        )
        session = object_session(parent)
        intended = (
            None
            if session is None
            else _persisted_profile_progress(parent).intended_profile
        )
        if (
            session is not None
            and intended is not None
            and code != ProfileReasonCode.RECOVERY_WAITING
        ):
            # A wait for current conditions has its stall window; the same
            # refusal on every try is a platform fault to show, never to act on.
            for node_id in intended.scope.node_ids:
                note_repeat(
                    session,
                    load_subject(parent.id),
                    node_id,
                    code,
                    now=_aware(self._clock()),
                    detail=detail,
                )
        if session is not None and self._lifecycle.retry_pending(parent):
            progress = _persisted_profile_progress(parent)
            if self._retry_eligible(session, parent):
                self._park_for_retry(
                    parent, progress, list(blockers) or [make_blocker(code, detail)]
                )
            else:
                self._end_backoff(session, parent, progress, _aware(self._clock()))
        return self._application_view(parent)

    def _decline_retry_application(
        self,
        application_id: str,
        code: str,
        detail: str,
        blockers: Sequence[OperationBlocker] = (),
    ) -> FleetProfileApplicationView:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        def decline_retry(session: Session) -> FleetProfileApplicationView:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )
            return self._decline_retry(row, code, detail, blockers)

        declined = transition(self._sessions, decline_retry)
        if isinstance(declined, Applied):
            return declined.value
        with self._sessions() as session:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )
            return self._application_view(row)

    def _decline_stale_retry(
        self,
        application_id: str,
        error: FleetProfileReviewStale | _FleetProfileSupersededIntentConflict,
    ) -> FleetProfileApplicationView:
        """A replay its review no longer covers waits, unless a newer request
        took a Spark of its scope.

        A replay plans the whole accepted scope again. Once a newer accepted
        intent owns one of those Sparks, the replay could only undo that
        request's work: the newest request steers, so this load is superseded
        and the newer load carries its assignments on. Otherwise the stale
        review is a wait and the load keeps backing off.

        "Newer" is the acceptance order, never a Spark's workload ordinal: a
        load fences only its own Sparks, at one more than their highest
        ordinal, so a newer load can hold this load's very ordinal on another
        Spark of the scope.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        def decline_stale(session: Session) -> FleetProfileApplicationView:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )
            intended = _persisted_profile_progress(row).intended_profile
            # A continuing executor's adopter owns its work: the replay ends it,
            # superseded by the adopter that carries its assignments on.
            selection = session.get(FleetProfileSelection, 1)
            adopter: str | None = None
            try:
                if selection is not None and _adopted_application_scope(session, row):
                    adopter = selection.application_id
                taken = (
                    self._lifecycle.retry_pending(row)
                    and intended is not None
                    and (
                        adopter is not None
                        or _newer_profile_intent_overlaps(
                            session,
                            _application_order_key(session, row),
                            set(intended.scope.node_ids),
                        )
                    )
                )
            except FleetProfileConflict:
                # An unreadable lineage proves no newer request: the stale
                # review stays a wait, which the recovery scan ends.
                taken = False
            if not taken:
                return self._decline_retry(
                    row, ProfileReasonCode.RETRY_CONFLICT, str(error)
                )
            self._lifecycle.supersede(
                row,
                str(error),
                _aware(self._clock()),
                code=SupersedeCode.SUPERSEDED_BY_INTENT,
                by=adopter,
                session=session,
            )
            return self._application_view(row)

        declined = transition(self._sessions, decline_stale)
        if isinstance(declined, Applied):
            return declined.value
        with self._sessions() as session:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )
            return self._application_view(row)

    def retry(
        self,
        application_id: str,
        *,
        request_key: str,
        actor: str,
        automatic_cache_recovery: bool = False,
    ) -> FleetProfileApplicationView:
        """Persist a new reconciliation attempt, retaining the original receipt.

        What cannot be reconciled now (a child the executor cannot show, a scope or
        assignment set that changed, a plan that is not admissible yet) leaves the
        receipt parked or noted and returns it; only a request for something that
        cannot be retried at all is refused. A deterministic internal refusal of
        the plan made afresh here ends the load failed with it as evidence,
        since every later retry would repeat it unchanged.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        decline: tuple[str, str] | None = None
        with self._sessions() as session:
            if not automatic_cache_recovery:
                self._authorize(session, actor)
            replay = session.scalar(
                select(FleetProfileApplication).where(
                    FleetProfileApplication.request_key == request_key
                )
            )
            if replay is not None:
                progress = _persisted_profile_progress(replay)
                if (
                    progress.retry_of_application_id != application_id
                    or replay.actor != actor
                ):
                    raise FleetProfileInvalid(
                        "Recovery request identity was reused for another application",
                        reason=InvalidRequestReason.CONFLICT,
                    )
                return self._matching_application(
                    replay,
                    session=session,
                    profile_id=replay.profile_id,
                    actor=actor,
                    reviewed_digest=None,
                    retry_of_application_id=application_id,
                )
            parent = session.get(FleetProfileApplication, application_id)
            if parent is None:
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )
            progress = _persisted_profile_progress(parent)
            if parent.state not in fleet_profile_states.RETRY_FROM:
                return self._application_view(parent)
            if _adopted_application_scope(session, parent):
                # Only the selection's own lineage retries (edge (c)): a
                # continuing executor's replay is refused before any resume,
                # wait or preparation, and ends superseded by its adopter.
                session.close()
                return self._decline_stale_retry(
                    application_id,
                    _FleetProfileSupersededIntentConflict(
                        "A newer selected load continues this executor"
                    ),
                )
            operation_kind = progress.operation_kind or ProfileOperationKind.APPLY.value
            if operation_kind != ProfileOperationKind.APPLY.value:
                decline = (
                    ProfileReasonCode.RETRY_INTENT_UNAVAILABLE,
                    "Accepted operation intent is unavailable",
                )
            if decline is None and progress.intended_profile is None:
                decline = (
                    ProfileReasonCode.RETRY_INTENT_UNAVAILABLE,
                    "the receipt carries no accepted intent to recover",
                )
            adapter = self._switch_adapter
            if decline is None and parent.current_operation_id is not None:
                if adapter is None:
                    decline = (
                        ProfileReasonCode.RETRY_EXECUTOR_UNAVAILABLE,
                        "the Run/Switch executor is not bound yet",
                    )
                else:
                    try:
                        child = adapter.get(
                            parent.current_operation_id, session=session
                        )
                    except KeyError, RuntimeError, ValueError:
                        # The child's record is gone: the step is issued again under
                        # its deterministic identity, and its owner reconciles what
                        # it already did (it is adopted, not repeated).
                        child = None
                    # A child still working is resumed however long it took,
                    # unless the present refused its accepted plan: resuming
                    # repeats that refusal, so the load is planned again below.
                    if (
                        child is not None
                        and child.state in _CHILD_PENDING_STATES
                        and _stale_plan_signature(progress) is None
                    ):
                        # End this read before the resume takes its row lock.
                        parent_id = parent.id
                        session.close()
                        try:
                            resumed = self._resume_live_child(parent_id)
                        except ConstraintReplan:
                            # A claim of its plan was taken meanwhile: plan
                            # again below instead of resuming that plan.
                            resumed = None
                        if resumed is not None:
                            return resumed
            persisted_plan = (
                None
                if decline is not None
                else _reviewed_profile_plan(parent, session=session)
            )
            if isinstance(persisted_plan, Residue):
                decline = (
                    ProfileReasonCode.RETRY_REVIEW_UNAVAILABLE,
                    persisted_plan.note,
                )
            intended = progress.intended_profile
            cache_loss_recovery = (
                adapter is not None
                and decline is None
                and adapter.recoverable_cache_loss(parent.id, session=session)
            )
            # Read once here, never under the admission's row locks.
            parent_failure = (
                None
                if decline is not None
                else self._replay_failure(session, parent, progress)
            )
        if (
            decline is not None
            or persisted_plan is None
            or isinstance(persisted_plan, Residue)
            or intended is None
        ):
            code, detail = decline or (
                ProfileReasonCode.RETRY_INTENT_UNAVAILABLE,
                "the receipt carries no accepted intent to recover",
            )
            return self._decline_retry_application(application_id, code, detail)
        preview = self.preview(
            persisted_plan.profile_id,
            execution_assignments=tuple(intended.assignments),
            profile_name=persisted_plan.profile_name,
            profile_digest=intended.profile_digest,
            accepted_intent=intended,
            accepted_profile_revision=persisted_plan.profile_revision,
            accepted_profile_definition=persisted_plan.profile_definition,
            allow_pending_cache_rebuild=cache_loss_recovery,
            profile_application_id=application_id,
        )
        if not preview.allowed:
            blockers = _preview_blockers(preview) + self._request_preparations(
                preview, actor=actor, application_id=application_id
            )
            return self._decline_retry_application(
                application_id,
                ProfileReasonCode.RECOVERY_WAITING,
                "current Fleet conditions do not admit the accepted plan yet",
                blockers,
            )
        if tuple(preview.scope.node_ids) != tuple(intended.scope.node_ids):
            return self._decline_retry_application(
                application_id,
                ProfileReasonCode.RECOVERY_SCOPE_CHANGED,
                "the fleet scope changed since the application was accepted",
            )
        expected_assignments = {
            assignment.id: (
                assignment.recipe_revision_id,
                assignment.desired_state,
                tuple(node.node_id for node in assignment.nodes),
            )
            for assignment in intended.assignments
        }
        observed_assignments = {
            assignment.assignment_id: (
                assignment.recipe_revision_id,
                assignment.desired_state,
                tuple(assignment.node_ids),
            )
            for assignment in preview.assignments
        }
        if observed_assignments != expected_assignments:
            return self._decline_retry_application(
                application_id,
                ProfileReasonCode.RECOVERY_ASSIGNMENTS_CHANGED,
                "the assignments changed since the application was accepted",
            )
        try:
            _require_recovery_preparations(persisted_plan, preview)
            # The worker owns an automatic retry and comes back to it on every
            # backoff. A try-lock never queues, so heartbeats that write the
            # node rows often enough refuse every try for ever: after repeated
            # attempts it queues for its locks, bounded by the patient timeout.
            with patient_admission(progress.attempt if automatic_cache_recovery else 0):
                admitted = self._queue_application(
                    preview,
                    request_key=request_key,
                    actor=actor,
                    operation_kind=operation_kind,
                    retry_of_application_id=application_id,
                    parent_failure=parent_failure,
                    automatic_cache_recovery=automatic_cache_recovery,
                    platform_maintenance=automatic_cache_recovery,
                )
        except (
            FleetProfileReviewStale,
            _FleetProfileSupersededIntentConflict,
        ) as error:
            # An adopted lane may continue, but replaying its original whole
            # scope would undo the newer load. End it instead of parking it.
            return self._decline_stale_retry(application_id, error)
        except FleetProfileAdmissionDefect as error:
            # An internal contract or database constraint refused the plan
            # this retry made from current state: the next retry makes the same
            # plan and is refused alike, so the load ends failed with it as
            # evidence (ENDING_BLOCKER_CODES), as a pending admission does.
            return self._decline_retry_application(
                application_id, ProfileReasonCode.ADMISSION_DEFECT, str(error)
            )
        except (FleetProfileConflict, UnknownOutcomeError) as error:
            # Queue admission has rolled back. An observation cannot enlarge
            # accepted effects; their owner re-observes within its original budget.
            return self._decline_retry_application(
                application_id, ProfileReasonCode.RETRY_CONFLICT, str(error)
            )
        except (KeyError, ValueError) as error:
            # Any other refusal is internal bookkeeping. One that clears by
            # itself waits; a deterministic one is a defect that every retry
            # would repeat with no change elsewhere, so it ends the load.
            if disposition(error) is not Disposition.FAIL:
                return self._decline_retry_application(
                    application_id, ProfileReasonCode.RETRY_CONFLICT, str(error)
                )
            return self._decline_retry_application(
                application_id, ProfileReasonCode.ADMISSION_DEFECT, error_detail(error)
            )
        with suppress(SQLAlchemyError), self._sessions.begin() as session:
            for node_id in intended.scope.node_ids:
                note_success(session, load_subject(application_id), node_id)
        return admitted

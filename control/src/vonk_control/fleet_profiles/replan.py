"""Replan for Fleet profiles."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from typing import cast as _typing_cast

from pydantic import ValidationError
from sqlalchemy.orm import Session, object_session
from vonk_forge_contracts import RecipeDefinition

from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_agent_protocol.reason_codes.runs import SupersedeCode
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
    FleetProfileIntendedConfiguration,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileAssignment
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.fleet_profiles import states as fleet_profile_states
from vonk_control.fleet_profiles.assessment_support import (
    _preview_blockers,
    _profile_preview_is_waitable,
    _progress_with_blockers,
)
from vonk_control.fleet_profiles.assignment_assessment import (
    ImageBasis,
    _assignment_rows,
    _assignment_state,
)
from vonk_control.fleet_profiles.contracts import FleetProfileConflict
from vonk_control.fleet_profiles.dependencies import _LOGGER
from vonk_control.fleet_profiles.persistence import (
    _intended_profile,
    _owns_pending_admission,
    _persisted_profile_plan,
    _persisted_profile_progress,
    _stored_recipe,
    _unreadable_revisions,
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
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.fleet import FleetProfile, FleetProfileApplication
from vonk_control.operations.blockers import (
    OperationBlocker,
    bound_blockers,
    make_blocker,
)
from vonk_control.optimistic import Applied, Stale, transition
from vonk_control.settings import PROFILE_STALL_WINDOW_SECONDS
from vonk_control.waits.persisted import schedule_wait
from vonk_control.waits.stall_window import Verdict, progress_verdict

if TYPE_CHECKING:
    from vonk_control.fleet_profiles.service import FleetProfileService
    from vonk_control.fleet_profiles.service import (
        FleetProfileService as _FleetProfileService,
    )


def _revision_label(session: Session, item: FleetProfileAssignment) -> str:
    """The recipe title and release version of an assignment's revision."""

    revision = session.get(CatalogDocumentRevision, item.recipe_revision_id)
    document = _stored_recipe(revision) if revision else None
    version = (
        document.release.version if isinstance(document, RecipeDefinition) else None
    )
    return (
        f"{item.recipe_title} {version}"
        if isinstance(version, str)
        else item.recipe_title
    )


class FleetProfileService:
    def _defer_exact_step(
        self,
        row: FleetProfileApplication,
        progress: FleetProfileApplicationProgress,
        reason: str,
        now: datetime,
        *,
        code: str = ProfileReasonCode.RETRY_CONFLICT,
        ending: Sequence[OperationBlocker] = (),
        blockers: Sequence[OperationBlocker] = (),
    ) -> None:
        """Continue the same accepted queue/child identity without replacement admission.

        A wait is not a failure: the load keeps waiting with its reason on the
        bounded retry clock, however long it takes. Only a cancel request or a
        newer load ends it, or a blocker no wait can clear (``ending``): the
        load ends failed with it.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        session = object_session(row)
        if (
            ending
            and session is not None
            and self._end_definite_wait(row, ending, session)
        ):
            return
        progress.attempt += 1
        due = FleetProfileAdapter.next_retry(row.id, progress.attempt, now)
        schedule_wait(row, due)
        progress.blockers = bound_blockers(blockers or [make_blocker(code, reason)])
        row.progress = progress.model_dump(mode="json")
        row.status_reason = reason[:512]
        row.updated_at = now

    def _replan_admitted(
        self, row: FleetProfileApplication, error: BaseException, now: datetime
    ) -> None:
        """An accepted plan the present refuses is planned again, never retried.

        The load fails its step with the refusal: it backs off, and its
        automatic recovery reviews the same intent against the present and
        admits that fresh plan as its successor.  A recovery that cannot be
        planned, or that keeps meeting the same refusal, ends the lineage
        failed with it (the recovery's own ending and repeat budget).
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        progress = _persisted_profile_progress(row)
        progress.blockers = bound_blockers(
            [make_blocker(ProfileReasonCode.STALE_PLAN, str(error))]
        )
        row.progress = progress.model_dump(mode="json")
        self._lifecycle.fail(
            row, ProfileReasonCode.STALE_PLAN, now, session=object_session(row)
        )

    def _defer_on_residue(
        self,
        row: FleetProfileApplication,
        progress: FleetProfileApplicationProgress,
        residue: Residue,
        now: datetime,
    ) -> None:
        """Wait for unreadable own evidence for one stall window, then end.

        Unreadable evidence is not a live owner of the wait: if it reads again
        within the window the load continues; otherwise it has stalled and ends
        failed with that evidence (never as a cancel nobody asked for).
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        since = progress.residue_since or now
        if (
            progress_verdict(
                started_at=since,
                progressed_at=None,
                window=timedelta(seconds=PROFILE_STALL_WINDOW_SECONDS),
                now=now,
            )
            is Verdict.STALLED
        ):
            session = object_session(row)
            assert session is not None
            schedule_wait(row, None)
            progress.blockers = bound_blockers(
                [make_blocker(ProfileReasonCode.RETRY_CONFLICT, residue.note)]
            )
            row.progress = progress.model_dump(mode="json")
            self._lifecycle.fail(
                row,
                f"{ProfileReasonCode.RETRY_CONFLICT}: accepted evidence stayed "
                f"unreadable for {PROFILE_STALL_WINDOW_SECONDS}s: {residue.note}",
                now,
                session=session,
            )
            return
        progress.residue_since = since
        self._defer_exact_step(row, progress, residue.note, now)

    def _step_unissued(self, application_id: str, residue: Residue) -> bool:
        """A step could not be issued: the load waits for the evidence.

        Missing, damaged and stale evidence follows the same exact step; only a
        cancel request or a newer accepted intent ends this request.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        def defer(session: Session) -> None:
            row = session.get(FleetProfileApplication, application_id)
            if row is None or row.state not in fleet_profile_states.IN_FLIGHT:
                return
            progress = _persisted_profile_progress(row)
            if progress.cancellation is None:
                self._defer_on_residue(row, progress, residue, _aware(self._clock()))

        return not isinstance(transition(self._sessions, defer), Stale)

    def _replan_blocked_application(
        self, application_id: str, blocked: FleetProfilePreview, actor: str
    ) -> FleetProfilePreview | None:
        """Bind a waiting load to its plan once nothing blocks it any more.

        Returns the admissible plan, now bound to the accepted intent, or
        ``None`` while conditions still block it (the reasons are recorded and
        the preparation it needs is requested again).

        The load has issued nothing, so it plans from the fleet as it is now:
        a workload that appeared while it waited is stopped like any other the
        profile replaces. Only a newer request ends it (its own supersession
        and the admission fence), never a changed fleet.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        try:
            with self._sessions() as session:
                row = session.get(FleetProfileApplication, application_id)
                if row is None:
                    return None
                intended = _intended_profile(row, session=session)
                # A waiting load names a selection only when it repairs it.
                repair = row.selection_generation is not None
            if isinstance(intended, Residue):
                self._step_unissued(application_id, intended)
                return None
            if any(
                reason.code == ProfileReasonCode.RECIPE_UNAVAILABLE
                for reason in blocked.reasons
            ):
                # No effects have been issued. Resolve the missing choices from
                # the same accepted draft, rather than admitting its partial set.
                fresh = self.preview(
                    blocked.profile_id, excluded_application_id=application_id
                )
                # ``fresh`` reviews the saved row, so it records that row's
                # revision: a save since acceptance shows as a different one.
                if (
                    fresh.profile_revision != blocked.profile_revision
                    or fresh.scope.node_ids != intended.scope.node_ids
                ):
                    self._defer_pending_application(
                        application_id,
                        "Accepted profile content or fleet scope differs from observation",
                        blockers=_preview_blockers(blocked),
                    )
                    return None
                # The saved revision is the accepted one, so the plan keeps the
                # accepted identity: a newer Controller may hash it differently.
                fresh = fresh.model_copy(
                    update={"profile_digest": intended.profile_digest}
                )
            else:
                fresh = self.preview(
                    blocked.profile_id,
                    execution_assignments=tuple(intended.assignments),
                    profile_name=blocked.profile_name,
                    profile_digest=intended.profile_digest,
                    accepted_intent=intended,
                    accepted_profile_revision=blocked.profile_revision,
                    accepted_profile_definition=blocked.profile_definition,
                    excluded_application_id=application_id,
                    repair=repair,
                )
        except (FleetProfileConflict, KeyError) as error:
            self._defer_pending_application(
                application_id,
                str(error) or "Profile admission evidence is unavailable",
                blockers=_preview_blockers(blocked),
                wait_for_space=True,
            )
            return None
        if not fresh.allowed:
            # This is already the fresh review against current inventory; if
            # its storage wait stalls, start a new window rather than asking
            # for another review in the same call.
            self._wait_for_conditions(
                application_id, fresh, actor, replan_on_stall=False
            )
            return None

        def bind_plan(session: Session) -> bool:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                return False
            progress = _persisted_profile_progress(row)
            if not _owns_pending_admission(row, progress):
                return False
            pending_digest = _digest(
                {
                    "schema_version": 2,
                    "reconciliation_digest": fresh.plan_digest,
                    "retry_of_application_id": None,
                    "request_key": row.request_key,
                }
            )
            assert progress.intended_profile is not None
            row.plan = fresh.model_copy(
                update={"plan_digest": pending_digest}
            ).model_dump(mode="json")
            schedule_wait(row, _aware(self._clock()))
            row.plan_digest = pending_digest
            bound_progress = _progress_with_blockers(
                progress.model_copy(
                    update={
                        "intended_profile": progress.intended_profile.model_copy(
                            update={
                                "reviewed_plan_digest": fresh.plan_digest,
                                "assignments": list(fresh.resolved_assignments),
                                "scope": progress.intended_profile.scope.model_copy(
                                    update={"node_ids": fresh.scope.node_ids}
                                ),
                            }
                        ),
                        "total_steps": len(fresh.steps),
                    }
                ),
                [],
            )
            transition_application(
                row,
                bound_progress,
                state=row.state,
                admission=AdmissionState.PENDING,
            )
            row.updated_at = _aware(self._clock())
            return True

        bound = transition(self._sessions, bind_plan)
        if isinstance(bound, Stale):
            return None
        return fresh if bound.value else None

    def _follow_newest_recipe_revisions(self, application_id: str, actor: str) -> bool:
        """Re-plan a load that has not started anything on the newest recipes.

        A load waiting to be admitted (for example for a runtime image) has
        touched no Spark yet, so nothing running is swapped by following the
        recipe: profile loads always use the newest revision.  The saved
        profile must be the one that was accepted; a changed profile is a new
        intent and keeps superseding this one.  A repair the Controller makes by
        itself moves only the members it repairs: one that serves keeps the
        revision it was accepted with.  Returns ``True`` when the application was
        re-planned against the newest revisions and the current Fleet.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        try:
            with self._sessions() as session:
                row = session.get(FleetProfileApplication, application_id)
                if row is None:
                    return False
                progress = _persisted_profile_progress(row)
                if (
                    not _owns_pending_admission(row, progress)
                    or row.current_operation_id is not None
                    or row.current_step != 0
                ):
                    return False
                intended = _intended_profile(row, session=session)
                plan = _persisted_profile_plan(row)
                if isinstance(intended, Residue) or isinstance(plan, Residue):
                    return False
                profile = session.get(FleetProfile, row.profile_id)
                if profile is None or _saved_since_review(
                    plan.profile_revision, profile.revision
                ):
                    return False
                newest = self._execution_assignments(session, self._choices(profile))
                accepted = {item.id: item for item in intended.assignments}
                if set(accepted) != {item.id for item in newest}:
                    return False
                moved = [
                    item
                    for item in newest
                    if item.recipe_revision_id != accepted[item.id].recipe_revision_id
                ]
                if not moved:
                    return False
                repair = row.selection_generation is not None
                if repair:
                    current = [accepted[item.id] for item in moved]
                    unreadable = _unreadable_revisions(session, current)
                    rows = _assignment_rows(session, current)
                    served = {
                        item.id
                        for item in current
                        if item.id not in unreadable
                        and _assignment_state(
                            session, item, image=ImageBasis.LOADED, rows=rows
                        ).current_state
                        == item.desired_state
                    }
                    moved = [item for item in moved if item.id not in served]
                    if not moved:
                        return False
                    newest = tuple(
                        accepted[item.id] if item.id in served else item
                        for item in newest
                    )
                versions = [_revision_label(session, item) for item in moved]
                followed = intended.model_copy(
                    update={"assignments": sorted(newest, key=lambda item: item.id)}
                )
                fresh = self.preview(
                    row.profile_id,
                    execution_assignments=tuple(followed.assignments),
                    profile_name=plan.profile_name,
                    profile_digest=followed.profile_digest,
                    accepted_intent=followed,
                    accepted_profile_revision=plan.profile_revision,
                    accepted_profile_definition=plan.profile_definition,
                    excluded_application_id=application_id,
                    repair=repair,
                )
        except FleetProfileConflict, ValidationError, KeyError:
            # The ordinary admission path reports whatever is unresumable.
            return False
        blockers: list[OperationBlocker] = []
        if not fresh.allowed and _profile_preview_is_waitable(fresh):
            blockers = _preview_blockers(fresh) + self._request_preparations(
                fresh, actor=actor, application_id=application_id
            )
        reason = (
            f"Recipe updated to {', '.join(versions)}; re-planned."
            if versions
            else "Recipe updated; re-planned."
        )
        now = _aware(self._clock())

        def record_followed(session: Session) -> bool:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                return False
            progress = _persisted_profile_progress(row)
            if (
                not _owns_pending_admission(row, progress)
                or row.current_operation_id is not None
                or row.current_step != 0
                or progress.intended_profile != intended
            ):
                return False
            pending_digest = _digest(
                {
                    "schema_version": 2,
                    "reconciliation_digest": fresh.plan_digest,
                    "retry_of_application_id": None,
                    "request_key": row.request_key,
                }
            )
            row.plan = fresh.model_copy(
                update={"plan_digest": pending_digest}
            ).model_dump(mode="json")
            schedule_wait(row, now)
            row.plan_digest = pending_digest
            followed_progress = _progress_with_blockers(
                progress.model_copy(
                    update={
                        "intended_profile": followed.model_copy(
                            update={
                                "reviewed_plan_digest": fresh.plan_digest,
                                "scope": followed.scope.model_copy(
                                    update={"node_ids": fresh.scope.node_ids}
                                ),
                            }
                        ),
                        "total_steps": len(fresh.steps),
                    }
                ),
                blockers,
                admission_attempt=0,
            )
            transition_application(
                row,
                followed_progress,
                state=_LifecycleState.QUEUED.value,
                admission=AdmissionState.PENDING,
            )
            self._lifecycle.project(
                row, now, state=_LifecycleState.QUEUED, reason=reason, session=session
            )
            return True

        recorded = transition(self._sessions, record_followed)
        if isinstance(recorded, Stale):
            return False
        return recorded.value

    def _followed_intent(
        self,
        session: Session,
        profile_id: str,
        intended: FleetProfileIntendedConfiguration,
        profile_revision: int | None,
    ) -> tuple[FleetProfileIntendedConfiguration, str] | None:
        """The accepted intent moved onto the newest readable revisions, and why.

        Profiles follow the newest revision.  An accepted assignment whose
        recipe revision no longer reads can never be planned again, so it moves
        to the newest readable revision of the same recipe choice (identified by
        that revision's content digest); every other assignment stays exactly
        as accepted.  ``None`` when every accepted revision reads, when the
        saved profile changed (a new intent, loaded explicitly), or when a
        choice has no readable revision (the load stays ended, naming it).
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        unreadable = _unreadable_revisions(session, intended.assignments)
        if not unreadable:
            return None
        profile = session.get(FleetProfile, profile_id)
        if profile is None or _saved_since_review(profile_revision, profile.revision):
            return None
        try:
            newest = {
                item.id: item
                for item in self._execution_assignments(session, self._choices(profile))
            }
        except FleetProfileConflict, ValidationError:
            return None
        assignments: list[FleetProfileAssignment] = []
        moves: list[str] = []
        for item in intended.assignments:
            stale = unreadable.get(item.id)
            if stale is None:
                assignments.append(item)
                continue
            successor = newest.get(item.id)
            revision = (
                session.get(CatalogDocumentRevision, successor.recipe_revision_id)
                if successor is not None
                else None
            )
            if successor is None or revision is None or revision.id == stale.id:
                return None
            assignments.append(successor)
            moves.append(
                f"recipe revision {stale.id} no longer reads; following "
                f"{_revision_label(session, successor)} revision {revision.id} "
                f"(digest {revision.content_digest})"
            )
        return intended.model_copy(update={"assignments": assignments}), "; ".join(
            moves
        )

    def _hand_over_to_follower(
        self, application_id: str, follower_id: str, moves: str
    ) -> None:
        """The backing-off load names the fresh load that follows the newest
        revision.

        It is superseded by that load (nothing is issued or stopped), keeping
        its own failure in the reason, so whoever watches it follows the new
        load instead of reporting a failure of the recipe.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        def hand_over(session: Session) -> str | None:
            row = session.get(FleetProfileApplication, application_id)
            if row is None or not self._lifecycle.retry_pending(row):
                return None
            earlier = (row.status_reason or "").strip()
            reason = (
                f"{moves}: load {follower_id} follows it"
                + (f"; earlier failure: {earlier}" if earlier else "")
            )[:512]
            self._lifecycle.supersede(
                row,
                reason,
                _aware(self._clock()),
                code=SupersedeCode.SUPERSEDED_BY_INTENT,
                by=follower_id,
                session=session,
            )
            return reason

        handed = transition(self._sessions, hand_over)
        if isinstance(handed, Applied) and handed.value is not None:
            _LOGGER.info("profile application %s: %s", application_id, handed.value)

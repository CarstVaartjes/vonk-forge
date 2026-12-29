"""Cancellation for Fleet profiles."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from typing import cast as _typing_cast

from sqlalchemy import select, true, update

from vonk_agent_protocol.agent_words import (
    ProfileCancellationCause,
    ProfileOperationKind,
)
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.reason_codes.runs import SupersedeCode
from vonk_agent_protocol.state_machines import (
    DesiredAssignmentState,
    ObservedAssignmentState,
)
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.categorized_errors import MissingRecord
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationCancellationIntent,
    FleetProfileApplicationProgress,
    FleetProfileIntendedConfiguration,
)
from vonk_control.fleet_profile_contract.review import FleetProfileApplicationView
from vonk_control.fleet_profiles import states as fleet_profile_states
from vonk_control.fleet_profiles.assessment_support import (
    _deferral_code,
    _preview_blockers,
    _profile_preview_is_waitable,
    _storage_wait_of,
)
from vonk_control.fleet_profiles.assignment_assessment import (
    ImageBasis,
    _assignment_state,
)
from vonk_control.fleet_profiles.continuing_effects import _adopted_application_scope
from vonk_control.fleet_profiles.contracts import (
    FleetProfileAdmissionBusy,
    FleetProfileAdmissionEffectBusy,
    FleetProfileConflict,
    FleetProfileInvalid,
    _FleetProfileSupersededIntentConflict,
    _SelectedProfileSnapshot,
)
from vonk_control.fleet_profiles.persistence import (
    _application_effect_scope,
    _newer_pending_profile_load,
    _owns_pending_admission,
    _persisted_profile_plan,
    _persisted_profile_progress,
    _stored_progress,
)
from vonk_control.fleet_profiles.projection_support import (
    _aware,
    _repair_plan_digest,
)
from vonk_control.lifecycle.core import OBSERVE_BUDGET
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    retire_as_unknown,
)
from vonk_control.lifecycle.fleet_profile import FleetProfileAdapter
from vonk_control.lifecycle.types import Effect as _LifecycleEffect
from vonk_control.models.fleet import (
    AgentNode,
    FleetProfile,
    FleetProfileApplication,
    FleetProfileSelection,
)
from vonk_control.operations.blockers import OperationBlocker, make_blocker
from vonk_control.optimistic import Stale, transition
from vonk_control.settings import PROFILE_STALL_WINDOW_SECONDS
from vonk_control.strict_json import read_stored_model
from vonk_control.waits.contract import typed_wait_reason
from vonk_control.waits.persisted import read_wait, schedule_wait
from vonk_control.waits.stall_window import stall_deadline
from vonk_control.workload_intent import take_workload_intent

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from vonk_control.fleet_profiles.service import FleetProfileService
    from vonk_control.fleet_profiles.service import (
        FleetProfileService as _FleetProfileService,
    )


class FleetProfileService:
    def cancel(
        self,
        application_id: str,
        *,
        profile_number: int,
        request_key: str,
        actor: str,
    ) -> FleetProfileApplicationView:
        """Persist one exact cancellation and reconcile only issued effects."""
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        try:
            parsed_key = uuid.UUID(request_key)
        except (TypeError, ValueError, AttributeError) as error:
            raise FleetProfileInvalid(
                "Profile cancellation request key is invalid",
                reason=InvalidRequestReason.MALFORMED,
            ) from error
        if str(parsed_key) != request_key:
            raise FleetProfileInvalid(
                "Profile cancellation request key is invalid",
                reason=InvalidRequestReason.MALFORMED,
            )

        with self._sessions() as snapshot_session:
            self._authorize(snapshot_session, actor)
            snapshot = snapshot_session.get(FleetProfileApplication, application_id)
            if snapshot is None:
                raise FleetProfileInvalid(
                    application_id, reason=InvalidRequestReason.MALFORMED
                )
            snapshot_number = snapshot_session.scalar(
                select(FleetProfile.number).where(
                    FleetProfile.id == snapshot.profile_id
                )
            )
            if snapshot_number != profile_number:
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )
            snapshot_scope = _application_effect_scope(snapshot)

        now = _aware(self._clock())
        cancellation: FleetProfileApplicationCancellationIntent | None = None
        waiting_only = False
        with self._admission_session(actor, node_ids=snapshot_scope) as session:
            row = session.get(FleetProfileApplication, application_id)
            if row is None:
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )
            if (
                session.scalar(
                    select(FleetProfile.number).where(FleetProfile.id == row.profile_id)
                )
                != profile_number
            ):
                raise MissingRecord(
                    application_id, reason=InvalidRequestReason.NOT_FOUND
                )

            progress = _persisted_profile_progress(row)
            plan = _persisted_profile_plan(row)
            scope = _application_effect_scope(row)
            if scope != snapshot_scope:
                # Observation raced another owner. Preserve its exact scope;
                # the next observer re-reads before taking admission locks.
                raise FleetProfileInvalid(
                    "Profile cancellation scope changed; submit the request again",
                    reason=InvalidRequestReason.CONFLICT,
                )
            previous = progress.cancellation
            if previous is not None:
                if previous.request_key != request_key:
                    raise FleetProfileInvalid(
                        "Profile cancellation already has a different request key",
                        reason=InvalidRequestReason.CONFLICT,
                    )
                if previous.actor != actor:
                    raise FleetProfileInvalid(
                        "Profile cancellation request key belongs to another actor",
                        reason=InvalidRequestReason.CONFLICT,
                    )
                # A replay follows the original durable receipt without
                # accepting a second request identity for the same stop.
                cancellation = previous
            else:
                if _adopted_application_scope(session, row) is not None:
                    # Continuing effects belong to the newer selected request.
                    # An older cancellation cannot mutate that newer authority.
                    raise FleetProfileInvalid(
                        "Profile effects belong to a newer selected request; "
                        "cancel that application instead",
                        reason=InvalidRequestReason.CONFLICT,
                    )
                # A load backing off for its retry is live: cancelling stops
                # that retry, and a child it still owns is reconciled by the same
                # fence and cancellation as for any live application.
                if row.state not in fleet_profile_states.LIVE:
                    raise FleetProfileInvalid(
                        f"Profile application already ended in {row.state}",
                        reason=InvalidRequestReason.CONFLICT,
                    )
                ordinal = progress.workload_intent_ordinal
                # A workload fence precedes every workload effect, so an issued
                # child without one is evidence this cancel cannot fence: it is not
                # refused for it (a cancel always completes).  It is driven like any
                # other: the child is asked to stop and observed, and the cancel ends
                # within its budget with that child's effect recorded.
                has_child = (
                    progress.switch_adapter is not None
                    or row.current_operation_id is not None
                )
                cancel_ordinal: int | None = None
                adopted_ordinals = (
                    {
                        node_id: effect.workload_intent_ordinal
                        for effect in plan.effects.adopted
                        for node_id in effect.node_ids
                    }
                    if not isinstance(plan, Residue)
                    else {}
                )
                if ordinal is not None or adopted_ordinals:
                    nodes = (
                        tuple(
                            session.scalars(
                                select(AgentNode)
                                .where(AgentNode.node_id.in_(scope))
                                .order_by(AgentNode.node_id)
                            )
                        )
                        if scope
                        else ()
                    )
                    # A node whose fence is not this application's is owned by a
                    # newer (or an unrecorded) intent: it is left alone, and the
                    # cancel completes for the nodes this application still owns.
                    # The conditional write decides it: a node a newer intent took
                    # after this read does not take the cancel's ordinal.
                    owned_by_application = {
                        node.node_id: node.workload_intent_ordinal
                        for node in nodes
                        if node.workload_intent_ordinal
                        == adopted_ordinals.get(node.node_id, ordinal)
                    }
                    cancel_ordinal, cancellable_nodes = take_workload_intent(
                        session,
                        owned_by_application,
                        at_least=max([ordinal or 0, *adopted_ordinals.values()]),
                    )
                    if cancellable_nodes:
                        adapter = self._switch_adapter
                        if adapter is None:
                            retire_as_unknown(
                                "profile-cancellation",
                                application_id,
                                BookkeepingReason.EVIDENCE_UNAVAILABLE,
                                "the cancellation executor is unavailable",
                            )
                        else:
                            adapter.request_superseded_workload_cancellation_in_session(
                                session, cancellable_nodes, cancel_ordinal, now
                            )
                cancellation = FleetProfileApplicationCancellationIntent(
                    request_key=request_key,
                    actor=actor,
                    requested_at=now,
                    cause=ProfileCancellationCause.OPERATOR.value,
                    workload_intent_ordinal=cancel_ordinal,
                )
                progress_data = progress.model_dump(mode="json")
                progress_data["cancellation"] = cancellation.model_dump(mode="json")
                row.progress = read_stored_model(
                    FleetProfileApplicationProgress,
                    canonical_message(progress_data),
                    strict=True,
                    from_json=True,
                ).model_dump(mode="json")
                # Nothing fenced or issued: the application only waits (for
                # preparation, build capacity or its turn), so the core cancels it
                # at once and leaves the running workload alone.  Otherwise the
                # cancel is driven by the worker (its stops are the core's, spaced
                # and bounded), never run inside this admission transaction.
                waiting_only = (
                    ordinal is None and not adopted_ordinals and not has_child
                )
                self._lifecycle.request_cancel(
                    row,
                    now,
                    reason=(
                        "Profile application cancelled before any workload "
                        "effect was issued; the running workload was not touched."
                        if waiting_only
                        else "Cancellation requested; reconciling issued profile effects."
                    ),
                    session=session,
                    run_commands=False,
                )

        if waiting_only:
            if not isinstance(plan, Residue):
                self._cancel_owned_preparations(application_id, plan, actor=actor)
            return self.application(application_id)
        adapter = self._switch_adapter
        if adapter is not None and cancellation is not None:  # pyright: ignore[reportUnnecessaryComparison]  # a None check pyright narrows away is kept unchanged
            request_cancellation = getattr(adapter, "request_cancellation", None)
            if callable(request_cancellation):
                request_cancellation(
                    application_id,
                    request_key=cancellation.request_key,
                    actor=cancellation.actor,
                )
        return self.application(application_id)

    def _observe_pending_cancellation(
        self, now: datetime, application_id: str | None = None
    ) -> bool:
        """Advance one due cancellation before selecting ordinary active work."""
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        adapter = self._switch_adapter
        if adapter is None:
            return False
        progress = FleetProfileApplication.progress
        cancellation = progress["cancellation"]
        cancellation_state = cancellation["state"].as_string()
        observation_due = FleetProfileApplication.next_action_at
        eligible = (
            FleetProfileApplication.state.in_(fleet_profile_states.LIVE)
            & cancellation_state.in_(fleet_profile_states.CANCEL_IN_FLIGHT)
            & (observation_due.is_(None) | (observation_due <= now))
        )
        with self._sessions() as session:
            candidate = session.scalar(
                select(FleetProfileApplication)
                .where(
                    FleetProfileApplication.id == application_id
                    if application_id is not None
                    else true()
                )
                .where(eligible)
                .order_by(
                    FleetProfileApplication.updated_at,
                    FleetProfileApplication.created_at,
                    FleetProfileApplication.id,
                )
                .limit(1)
            )
            if candidate is None:
                return False
            application_id = candidate.id
            try:
                intent = _persisted_profile_progress(candidate).cancellation
            except FleetProfileConflict:
                intent = None
        request_cancellation = getattr(adapter, "request_cancellation", None)
        if intent is not None and callable(request_cancellation):
            request_cancellation(
                application_id,
                request_key=intent.request_key,
                actor=intent.actor,
            )

        def _advance_observed(session: Session) -> bool:
            row = session.scalar(
                select(FleetProfileApplication)
                .where(
                    FleetProfileApplication.id == application_id
                    if application_id is not None  # pyright: ignore[reportUnnecessaryComparison]  # a None check pyright narrows away is kept unchanged
                    else true()
                )
                .where(eligible, FleetProfileApplication.id == application_id)
                .limit(1)
            )
            if row is None:
                return False
            plan = _persisted_profile_plan(row)
            current = _stored_progress(row)
            if isinstance(current, Residue):
                # A cancel always completes: evidence that cannot be read is an
                # unknown effect, recorded as such (the document is retained
                # untouched), not a reason to park the load for a person.  (An
                # unreadable *plan* is not needed to drive the cancel.)
                self._lifecycle.cancelled(
                    row,
                    "Profile application cancelled; its persisted effect evidence "
                    f"could not be read, so its effect is unknown: {current.note[:300]}",
                    now,
                    effect=_LifecycleEffect.UNKNOWN,
                    session=session,
                )
                return True
            intent = current.cancellation
            if intent is None or intent.state != LifecycleState.OBSERVING:
                return False
            if row.next_action_at is not None and _aware(row.next_action_at) > now:
                return False
            return self._advance_cancellation_in_session(
                session, row, plan, current, now
            )

        outcome = transition(self._sessions, _advance_observed)
        if isinstance(outcome, Stale):
            # Another writer changed or held the application row; yield and let
            # the next reconcile tick observe it again.
            return False
        return outcome.value

    def _wait_on_selection(
        self,
        selected: _SelectedProfileSnapshot,
        due: datetime,
        blockers: list[OperationBlocker],
        now: datetime,
    ) -> None:
        """Show what the standing profile waits for, unless a newer one is selected."""
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        def _record_wait(session: Session) -> None:
            selection = session.scalar(
                select(FleetProfileSelection).where(
                    FleetProfileSelection.singleton_id == 1
                )
            )
            if (
                selection is not None
                and selection.application_id == selected.application_id
                and selection.generation == selected.generation
            ):
                pending = FleetProfileSelection(
                    singleton_id=selection.singleton_id,
                    generation=selection.generation,
                    profile_id=selection.profile_id,
                    profile_revision=selection.profile_revision,
                    application_id=selection.application_id,
                    roster_digest=selection.roster_digest,
                    updated_at=selection.updated_at,
                    wait_evidence=selection.wait_evidence,
                    next_action_at=selection.next_action_at,
                )
                schedule_wait(
                    pending,
                    due,
                    now=now,
                    blockers=blockers,
                    reason=typed_wait_reason(
                        blockers[0].code, WaitReason.OBSERVATION_UNAVAILABLE
                    ),
                    deadline=stall_deadline(
                        now, None, timedelta(seconds=PROFILE_STALL_WINDOW_SECONDS)
                    ),
                )
                # Selection is not versioned. The guarded update writes the wait
                # only while the same generation is still selected, so a newer
                # selection can never inherit an older profile's wait.
                session.execute(
                    update(FleetProfileSelection)
                    .where(
                        FleetProfileSelection.singleton_id == 1,
                        FleetProfileSelection.application_id == selected.application_id,
                        FleetProfileSelection.generation == selected.generation,
                    )
                    .values(
                        wait_evidence=pending.wait_evidence,
                        next_action_at=pending.next_action_at,
                    )
                )

        # Yield immediately on lock contention so a background wait update never
        # stalls behind a concurrent profile selection write.
        transition(self._sessions, _record_wait)

    def _reconcile_selected_roster(self, now: datetime) -> bool:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        drift_signature: tuple[tuple[str, str], ...] = ()
        followed: tuple[FleetProfileIntendedConfiguration, str] | None = None
        previous_request_id: str | None = None
        previous_repair_digest: str | None = None
        repeat_due = now
        with self._sessions.begin() as session:
            selected = self._selected_profile_snapshot(session)
            if selected is None or isinstance(selected, Residue):
                # A damaged selected receipt is recorded; the ordinary
                # application worker fails it without blocking unrelated work.
                return False
            roster = tuple(
                session.scalars(
                    select(AgentNode.node_id)
                    .where(AgentNode.revoked_at.is_(None))
                    .order_by(AgentNode.node_id)
                )
            )
            roster_changed = roster != selected.roster_node_ids
            application = session.get(FleetProfileApplication, selected.application_id)
            selection = session.get(FleetProfileSelection, 1)
            if selection is not None and application is not None:
                dependency = read_wait(application)
                if dependency is not None:
                    schedule_wait(
                        selection,
                        dependency.next_check,
                        now=now,
                        reason=dependency.reason,
                        blockers=dependency.blockers,
                        deadline=dependency.dependency_deadline,
                    )
                elif (
                    selection.wait_evidence is not None
                    and application.state != LifecycleState.SUCCEEDED.value
                ):
                    schedule_wait(selection, None)
            if (
                application is not None
                and application.state == LifecycleState.SUCCEEDED.value
            ):
                drift_signature = tuple(
                    sorted(
                        (assignment.id, state.current_state)
                        for assignment in selected.intended.assignments
                        if assignment.desired_state == DesiredAssignmentState.RUNNING
                        for state in (
                            _assignment_state(
                                session,
                                assignment,
                                image=ImageBasis.LOADED,
                            ),
                        )
                        if state.current_state != ObservedAssignmentState.RUNNING
                    )
                )
                before = (
                    session.scalar(
                        select(FleetProfileApplication).where(
                            FleetProfileApplication.selection_generation
                            == selected.generation - 1,
                            FleetProfileApplication.state
                            == LifecycleState.SUCCEEDED.value,
                        )
                    )
                    if drift_signature
                    else None
                )
                carried_out = (
                    _persisted_profile_progress(before).intended_profile
                    if before is not None
                    else None
                )
                before_plan = (
                    _persisted_profile_plan(before) if before is not None else None
                )
                if carried_out is not None and (
                    _repair_plan_digest(before_plan)
                    == _repair_plan_digest(selected.plan)
                    if before_plan is not None and not isinstance(before_plan, Residue)
                    else carried_out.reviewed_plan_digest
                    == selected.intended.reviewed_plan_digest
                ):
                    repeat_due = FleetProfileAdapter.next_retry(
                        application.id, OBSERVE_BUDGET, _aware(application.updated_at)
                    )
            elif application is not None and self._retry_eligible(session, application):
                # The selected load backs off or failed, and cannot be replayed:
                # an accepted recipe revision no longer reads. A fresh load follows
                # the newest one (a failed load keeps its end).
                followed = self._followed_intent(
                    session,
                    selected.profile_id,
                    selected.intended,
                    selected.profile_revision,
                )
            if not roster_changed and not drift_signature and followed is None:
                if (
                    selection is not None
                    and application is not None
                    and application.state == LifecycleState.SUCCEEDED.value
                ):
                    schedule_wait(selection, None)
                return False
            if application is not None:
                if _newer_pending_profile_load(session, application):
                    return False
                previous = session.scalar(
                    select(FleetProfileApplication)
                    .where(
                        FleetProfileApplication.profile_id == selected.profile_id,
                        FleetProfileApplication.selection_generation
                        == selected.generation,
                        FleetProfileApplication.created_at > application.created_at,
                    )
                    .order_by(FleetProfileApplication.created_at.desc())
                    .limit(1)
                )
                if previous is not None:
                    if _owns_pending_admission(
                        previous, _persisted_profile_progress(previous)
                    ):
                        # The durable admission observer owns this retry, its
                        # reviewed content and its clock. Re-previewing here
                        # must neither conflict with it nor reset its backoff.
                        return False
                    previous_request_id = previous.id
                    previous_plan = _persisted_profile_plan(previous)
                    if not isinstance(previous_plan, Residue):
                        previous_repair_digest = _repair_plan_digest(previous_plan)

        # Preserve the accepted topology exactly. Preview compares it with the
        # current roster and owns the incomplete multi-Spark cleanup decision.
        accepted = selected.intended if followed is None else followed[0]
        assignments = tuple(accepted.assignments)
        preview = self.preview(
            selected.profile_id,
            execution_assignments=assignments,
            profile_name=selected.plan.profile_name,
            profile_digest=selected.intended.profile_digest,
            accepted_intent=accepted,
            accepted_profile_revision=selected.profile_revision,
            accepted_profile_definition=selected.plan.profile_definition,
            repair=True,
        )
        preview_repair_digest = _repair_plan_digest(preview)
        if preview_repair_digest == previous_repair_digest:
            # The same completed request has the same result. Its failure is
            # already visible; only changed content warrants another attempt.
            return False
        if (
            drift_signature
            and preview_repair_digest == _repair_plan_digest(selected.plan)
            and now < repeat_due
        ):
            # This very plan was carried out twice in a row and the drift is
            # still there: doing it again now gives the same result. It is
            # repeated at the ceiling of the backoff; changed content at once.
            self._wait_on_selection(
                selected,
                repeat_due,
                [
                    make_blocker(
                        WaitReason.RUNTIME_EFFECT_UNCONFIRMED,
                        f"Load {selected.application_id} succeeded and left the same plan to do: "
                        + ", ".join(
                            f"{item.recipe_title} is still {state}"
                            for identifier, state in drift_signature
                            for item in assignments
                            if item.id == identifier
                        ),
                    )
                ],
                now,
            )
            return False
        request_key = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                "vonk-forge:fleet-profile-reconcile:"
                f"{selected.application_id}:{selected.generation}:"
                f"{previous_request_id}:{preview.plan_digest}",
            )
        )
        if not preview.allowed and (
            followed is None or not _profile_preview_is_waitable(preview)
        ):
            # Keep the prior generation selected. The next normal worker tick
            # rechecks the same roster change after cache, capacity or roster
            # blockers clear; no failed application can poison reconciliation.
            # Missing assets are asked for now, so the recheck finds them.
            if _profile_preview_is_waitable(preview):
                self._request_preparations(preview, actor=selected.actor)
            # Standing desired state owns this admission wait even though no
            # replacement application can be accepted yet. Never leave drift
            # as a silent "Not placed" with no scheduled reconciliation.
            self._wait_on_selection(
                selected,
                FleetProfileAdapter.next_retry(selected.application_id, 1, now),
                _preview_blockers(preview)
                or [
                    make_blocker(
                        WaitReason.OBSERVATION_UNAVAILABLE,
                        "Standing profile admission observation is unavailable",
                    )
                ],
                now,
            )
            return False
        pending: FleetProfileApplicationView | None = None
        try:
            pending = self._create_pending_application(
                preview,
                request_key=request_key,
                actor=selected.actor,
                operation_kind=ProfileOperationKind.APPLY.value,
                select_profile=True,
                selection_precondition=selected,
            )
            if followed is not None:
                self._hand_over_to_follower(
                    selected.application_id, pending.id, followed[1]
                )
            if not preview.allowed:
                # The follower waits like any load, naming what it needs.
                self._wait_for_conditions(pending.id, preview, selected.actor)
                return True
            self._queue_application(
                preview,
                request_key=request_key,
                actor=selected.actor,
                operation_kind=ProfileOperationKind.APPLY.value,
                pending_application_id=pending.id,
                platform_maintenance=True,
            )
        except (FleetProfileAdmissionBusy, FleetProfileAdmissionEffectBusy) as error:
            if pending is None:
                raise
            self._defer_pending_application(
                pending.id,
                str(error),
                code=_deferral_code(error),
                storage=_storage_wait_of(error),
            )
        except _FleetProfileSupersededIntentConflict as error:
            if pending is None:
                raise
            self._finish_pending_admission(
                pending.id,
                state=LifecycleState.SUPERSEDED,
                reason=str(error),
                code=SupersedeCode.SUPERSEDED_BY_INTENT,
            )
        except FleetProfileConflict as error:
            if pending is None:
                raise
            self._finish_pending_admission(
                pending.id,
                state=LifecycleState.FAILED,
                reason=str(error) or "Profile reconcile failed",
            )
        return True

"""Validated atomic LiteLLM publication for database-authoritative recipe runs."""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.route_activation import SupervisorPhase
from vonk_agent_protocol.state_machines import RoutePublicationState, RunState
from vonk_agent_protocol.state_machines import RouteState as RunRouteState
from vonk_control.gateway.litellm import LiteLlmGeneration, ServedModelInfo
from vonk_control.gateway.route_runtime import RECIPE_ROUTE_AUTHORITY_ID
from vonk_control.jobs import states as job_states
from vonk_control.logging import log_event
from vonk_control.models.execution import RecipeRun, RunNode
from vonk_control.models.jobs import Job
from vonk_control.models.routes import RoutePublication, RoutePublicationOwner
from vonk_control.recipe_operations.observation_helpers import _run_is_one_shot
from vonk_control.recipe_routes.shared import (
    _LOGGER,
    _WITHDRAWAL_ATTEMPTS,
    _WITHDRAWAL_BACKOFF_SECONDS,
    HOLD_NOTES,
    STOP_DISPATCH_GRACE,
    RecipeEndpointAuthorityRefused,
    RecipeRankStopped,
    RecipeRouteError,
    RecipeRouteNotReady,
    RecipeRouteSuperseded,
    _aware,
    _Publication,
    _RecipeCandidate,
    _RecipeWithdrawal,
)
from vonk_control.runs.route_transitions import advance_route, withdraw_route
from vonk_control.runs.states import ENDED_RUN_STATES
from vonk_control.stored.states import RouteHold
from vonk_control.waits.persisted import schedule_wait

if TYPE_CHECKING:
    from vonk_control.recipe_routes.service import RecipeRouteService


def withdraw_run(
    self: RecipeRouteService,
    run_id: str,
    *,
    hold: RouteHold = RouteHold.STOP_PENDING,
    before_withdrawal: Callable[[Session], None] | None = None,
) -> LiteLlmGeneration | None:
    """Withdraw one run's route; the caller returns once a bundle without it is live."""

    return self.withdraw_runs(
        frozenset({run_id}), hold=hold, before_withdrawal=before_withdrawal
    )


def withdraw_runs(
    self: RecipeRouteService,
    run_ids: Iterable[str],
    *,
    hold: RouteHold = RouteHold.STOP_PENDING,
    before_withdrawal: Callable[[Session], None] | None = None,
) -> LiteLlmGeneration | None:
    """Withdraw these runs' routes with no transaction held by the caller.

    Claim in a short transaction (the withdrawal intent is durable with the
    claim, and the maintenance pass converges the live bundle on it after a
    crash), publish and await the acknowledgement with none open, then
    complete conditionally. Lifecycle paths that must see the route gone
    before they act call this first and then re-check
    :meth:`withdrawal_complete_in_session` in their own short transaction.

    The generation is ``None`` when a newer publication, which already
    excludes these runs through their durable intent, completed the
    withdrawal for us.

    ``hold`` names the follow-up the caller owes (a Stop dispatch or a
    recovery). A running run keeps it until the caller follows up; if it never
    does, that hold's rule publishes the route again
    (:func:`_bring_back_held_routes`).
    """
    run_ids = frozenset(run_ids)
    for attempt in range(_WITHDRAWAL_ATTEMPTS - 1):
        try:
            return self._withdraw_runs_once(run_ids, hold, before_withdrawal)
        except RecipeRouteSuperseded:
            # A newer publication replaced this claim. It was claimed after
            # our intent committed, so it excludes these runs too: do not
            # supersede it in turn (two withdrawals would take turns
            # superseding each other), wait for it, and claim again only
            # while the bundle still lists them.
            if self._withdrawn_after_backoff(run_ids, attempt):
                return None
    return self._withdraw_runs_once(run_ids, hold, before_withdrawal)


def _withdrawn_after_backoff(
    self: RecipeRouteService, run_ids: frozenset[str], attempt: int
) -> bool:
    time.sleep(random.uniform(0.0, _WITHDRAWAL_BACKOFF_SECONDS) * (attempt + 1))
    served = self.served_model_info()
    return self.decide_publication(
        lambda session: self.withdrawal_complete_in_session(session, run_ids, served)
    )


def _withdraw_runs_once(
    self: RecipeRouteService,
    run_ids: frozenset[str],
    hold: RouteHold = RouteHold.STOP_PENDING,
    before_withdrawal: Callable[[Session], None] | None = None,
) -> LiteLlmGeneration:
    served = self.served_model_info()

    def decide(session: Session) -> _Publication:
        withdrawal = self.prepare_withdrawal_in_session(session, run_ids, served)
        if before_withdrawal is not None:
            before_withdrawal(session)
        return self._withdrawal_publication(session, withdrawal, hold)

    publication = self.decide_publication(decide)
    return self._execute(publication)


def withdrawal_complete_in_session(
    self: RecipeRouteService,
    session: Session,
    run_ids: Iterable[str],
    served: ServedModelInfo,
) -> bool:
    """Whether the live bundle is the one without these runs' routes.

    Call inside :meth:`publication_transaction`, with ``served`` read before it
    opened (the bundle is read from disk, never under row locks). The withdrawal intent on a
    run says what should be live; this says it is: the completed
    publication, still the live marker, is the one a candidate without the
    runs would produce. A withdrawal that was claimed and never executed,
    or superseded by a publication that has not completed, is not complete.
    """

    run_ids = frozenset(run_ids)
    candidate = self.prepare_withdrawal_in_session(session, run_ids, served).candidate
    owner = session.get(RoutePublicationOwner, 1)
    publication = (
        session.get(RoutePublication, RECIPE_ROUTE_AUTHORITY_ID)
        if owner is not None and owner.authority_id == RECIPE_ROUTE_AUTHORITY_ID
        else None
    )
    if publication is None:
        # No publication is on record (the real publisher records one with
        # every activation, so this is only a stand-in publisher or a
        # database that never published): the runs' own route state is the
        # only evidence there is.
        return not any(
            run.route_state == RunRouteState.PUBLISHED
            for run in session.scalars(
                select(RecipeRun).where(RecipeRun.id.in_(set(run_ids)))
            )
        )
    assert owner is not None
    return (
        publication.state
        in (RoutePublicationState.COMPLETED, RoutePublicationState.ROUTES_WITHDRAWN)
        and publication.generation == owner.owner_generation
        and publication.plan_digest == candidate.state.digest
        and self._publisher.active_marker_digest()
        == publication.activation_marker_digest
    )


def prepare_withdrawal_in_session(
    self: RecipeRouteService,
    session: Session,
    initial_run_ids: frozenset[str],
    served: ServedModelInfo,
) -> _RecipeWithdrawal:
    excluded: dict[str, str | None] = dict.fromkeys(initial_run_ids)
    run_count = session.scalar(select(func.count()).select_from(RecipeRun)) or 0
    candidate: _RecipeCandidate | None = None
    for _attempt in range(run_count + 1):
        try:
            candidate = self.candidate_in_session(
                session,
                include_run_id=None,
                exclude_run_ids=frozenset(excluded),
                lock=True,
                served=served,
            )
            break
        except RecipeRouteError as error:
            if (
                error.run_id is None
                or error.run_id in excluded
                or not isinstance(
                    error, RecipeRankStopped | RecipeEndpointAuthorityRefused
                )
            ):
                raise
            excluded[error.run_id] = str(error)
    assert candidate is not None
    return _RecipeWithdrawal(
        candidate=candidate,
        excluded=excluded,
    )


def _withdrawal_effect(
    self: RecipeRouteService, withdrawal: _RecipeWithdrawal
) -> LiteLlmGeneration:
    candidate = withdrawal.candidate
    # A withdrawal is live once the supervisor confirms that no child serves
    # the routes it removed. The remaining routes come back with the new
    # child; waiting for its health would hold up the caller (a Stop
    # dispatch) for the whole LiteLLM restart. A withdrawal exposes nothing
    # new, so like the empty bundle it prepares no key grants: it never needs
    # a gateway that the previous route change may still be restarting, and
    # the API's grant loop narrows the grants afterwards.
    return (
        self._publisher.publish_recipe(candidate, required=SupervisorPhase.DRAINED)
        if candidate.state.aliases or candidate.state.switching
        else self._publish_empty(candidate.state.digest)
    )


def _withdrawal_publication(
    self: RecipeRouteService,
    session: Session,
    withdrawal: _RecipeWithdrawal,
    hold: RouteHold = RouteHold.HEALTH_RECOVERY,
) -> _Publication:
    claim = self._claim_in_session(session, withdrawal.candidate.state.digest)
    # A withdrawal is a safety decision: its intent is durable with the
    # claim, so a newer publication that supersedes this one already
    # excludes these runs and no withdrawal is ever lost.
    for run_id, refusal in sorted(withdrawal.excluded.items()):
        run = session.get(RecipeRun, run_id)
        if run is not None:
            _hold_excluded(self, run, refusal, hold)

    def complete(session: Session, generation: LiteLlmGeneration) -> None:
        self._record_withdrawal_in_session(session, withdrawal, generation, hold)

    return _Publication(
        claim=claim,
        effect=lambda: self._withdrawal_effect(withdrawal),
        complete=complete,
    )


def _record_withdrawal_in_session(
    self: RecipeRouteService,
    session: Session,
    withdrawal: _RecipeWithdrawal,
    generation: LiteLlmGeneration,
    hold: RouteHold,
) -> None:
    candidate = withdrawal.candidate
    self.projection_in_session(
        session,
        generation,
        state=(
            RoutePublicationState.COMPLETED
            if candidate.state.aliases or candidate.state.switching
            else RoutePublicationState.ROUTES_WITHDRAWN
        ),
    )
    for included_id in sorted(candidate.included):
        included = session.get(RecipeRun, included_id)
        if included is not None:
            included.version += 1
        if included is not None:
            advance_route(included, RunRouteState.PUBLISHED)
            included.route_generation = generation.generation
            included.route_digest = generation.route_digest
            included.route_error = None
            included.route_attempts = 0
            schedule_wait(included, None)
            included.updated_at = self._clock()
    for run_id, refusal in sorted(withdrawal.excluded.items()):
        run = session.get(RecipeRun, run_id)
        if run is None:
            log_event(
                _LOGGER,
                "recipe.route.target_gone",
                service="control-routes",
                run_id=run_id,
                reason=WaitReason.SCOPE_CHANGED.value,
            )
            continue
        _hold_excluded(self, run, refusal, hold)
        run.route_generation = generation.generation
        run.route_digest = generation.route_digest


def _hold_excluded(
    self: RecipeRouteService, run: RecipeRun, refusal: str | None, hold: RouteHold
) -> None:
    """Withdraw one run left out of the bundle, with its hold and what to show."""

    if refusal is not None:
        hold = RouteHold.HEALTH_RECOVERY
    run.version += 1
    withdraw_route(run, hold)
    note = HOLD_NOTES.get(hold) if run.route_hold is not None else None
    run.route_error = (
        f"{note}: {refusal}"[:512] if note and refusal is not None else note
    )
    run.updated_at = self._clock()


def maintain(self) -> bool:
    """Converge the live bundle on the served route set; no periodic renewal.

    The pass decides in one short transaction, performs the bundle effect
    with none open, and records the result conditionally.
    """

    served = self.served_model_info()
    step = self.decide_publication(
        lambda session: self._maintenance_step_in_session(session, served)
    )
    if isinstance(step, bool):
        return step
    self._execute(step)
    with self.sessions() as session:
        publication = session.get(RoutePublication, RECIPE_ROUTE_AUTHORITY_ID)
        activated = (
            publication.activation_marker_digest
            if publication is not None
            and publication.state == RoutePublicationState.COMPLETED
            else None
        )
    if activated is not None and (
        self.served_model_info().unreadable
        or self._publisher.active_marker_digest() != activated
    ):
        # Publishing the same bundle again gives the same result: an effect that
        # does not read back is repeated with the owner's backoff.
        raise RecipeRouteNotReady("the published route bundle does not read back")
    return True


def _bring_back_held_routes(self: RecipeRouteService, session: Session) -> bool:
    """Publish again every withdrawn route of a running run whose hold is over.

    One rule per ``RouteHold``; ``publication-ended`` belongs to the run reaper
    and a job run has no route. The worker publishes the pending route with a
    fresh budget, outside this maintenance transaction.
    """

    worked = False
    for run in session.scalars(
        select(RecipeRun)
        .where(
            RecipeRun.state == RunState.RUNNING,
            RecipeRun.route_state == RunRouteState.WITHDRAWN,
            or_(
                RecipeRun.route_hold.is_(None),
                RecipeRun.route_hold.in_(
                    (
                        RouteHold.STOP_PENDING,
                        RouteHold.HEALTH_RECOVERY,
                        RouteHold.OBSERVATION_MISSING,
                    )
                ),
            ),
        )
        .order_by(RecipeRun.created_at, RecipeRun.id)
    ):
        if run.route_hold is None and _run_is_one_shot(session, run):
            # A Controller without the column withdrew it.
            withdraw_route(run, RouteHold.JOB_RUN)
        elif _hold_is_over(session, run, _aware(self._clock())):
            log_event(
                _LOGGER,
                "recipe.route.restored",
                service="control-routes",
                run_id=run.id,
                hold=run.route_hold,
            )
            advance_route(run, RunRouteState.PENDING)
            run.route_error = None
            run.route_attempts = 0
            schedule_wait(run, self._clock())
            run.updated_at = self._clock()
        else:
            continue
        worked = True
    return worked


def _hold_is_over(session: Session, run: RecipeRun, now: datetime) -> bool:
    """Whether nothing holds this route any more (no hold: the health rule)."""

    if session.scalar(
        select(Job.id)
        .where(
            Job.kind.in_((AgentOperation.RECIPE_START, AgentOperation.RECIPE_STOP)),
            Job.state.in_(job_states.IN_FLIGHT),
            Job.owner_id == run.id,
        )
        .limit(1)
    ):
        return False  # its Stop or its recovery still decides
    if run.route_hold == RouteHold.STOP_PENDING:
        return _aware(run.updated_at) <= now - STOP_DISPATCH_GRACE
    nodes = session.scalars(select(RunNode).where(RunNode.run_id == run.id)).all()
    if run.route_hold == RouteHold.OBSERVATION_MISSING:
        return all(
            node.observed_run_generation == run.run_generation
            and node.observation_observed_at is not None
            for node in nodes
        )
    return all(node.state not in ENDED_RUN_STATES for node in nodes)


def _maintenance_step_in_session(
    self: RecipeRouteService, session: Session, served: ServedModelInfo
) -> bool | _Publication:
    if self._bring_back_held_routes(session):
        return True
    pending = session.get(RoutePublication, RECIPE_ROUTE_AUTHORITY_ID)
    if (
        pending is not None
        and pending.state == RoutePublicationState.WITHDRAWAL_PENDING
    ):
        return self._withdrawal_publication(
            session, self.prepare_withdrawal_in_session(session, frozenset(), served)
        )
    published = tuple(
        session.scalars(
            select(RecipeRun)
            .where(
                or_(
                    RecipeRun.route_state == RunRouteState.PUBLISHED,
                    # Only a route that was published before has accepted
                    # service to retain; a never-published failure has none.
                    (RecipeRun.route_state == RunRouteState.FAILED)
                    & RecipeRun.route_generation.is_not(None),
                )
            )
            .order_by(RecipeRun.created_at, RecipeRun.id)
        )
    )
    if not published:
        return self._maintain_empty_routes(session, served)
    not_running = frozenset(
        run.id for run in published if run.state != RunState.RUNNING
    )
    if not_running:
        for run in published:
            if run.id in not_running:
                log_event(
                    _LOGGER,
                    "recipe.route.withdrawn",
                    service="control-routes",
                    run_id=run.id,
                    reason=f"run is {run.state}",
                )
        return self._withdrawal_publication(
            session,
            self.prepare_withdrawal_in_session(session, not_running, served),
        )
    try:
        candidate = self.candidate_in_session(
            session,
            include_run_id=None,
            exclude_run_ids=frozenset(),
            lock=True,
            served=served,
        )
    except RecipeRouteError as error:
        if error.run_id is None:
            raise
        if not isinstance(error, RecipeRankStopped | RecipeEndpointAuthorityRefused):
            # Failure to reconstruct a candidate is not evidence that an
            # already accepted endpoint stopped serving. Initial route
            # publication still validates every candidate field.
            self._note_retained(error.run_id, [str(error)])
            raise
        log_event(
            _LOGGER,
            "recipe.route.withdrawn",
            service="control-routes",
            run_id=error.run_id,
            reason=str(error),
        )
        if session.get(RecipeRun, error.run_id) is None:
            return False
        return self._withdrawal_publication(
            session, self.prepare_withdrawal_in_session(session, frozenset(), served)
        )
    owner = session.get(RoutePublicationOwner, 1)
    publication = (
        session.get(RoutePublication, RECIPE_ROUTE_AUTHORITY_ID)
        if owner is not None and owner.authority_id == RECIPE_ROUTE_AUTHORITY_ID
        else None
    )
    current_digest = publication.plan_digest if publication is not None else None
    durable_current = (
        owner is not None
        and publication is not None
        and publication.state == RoutePublicationState.COMPLETED
        and publication.generation == owner.owner_generation
        # A missing, replaced or unreadable live marker or bundle is republished.
        and not served.unreadable
        and self._publisher.active_marker_digest()
        == publication.activation_marker_digest
    )
    candidate_changed = current_digest != candidate.state.digest
    if not durable_current or candidate_changed:
        claim = self._claim_in_session(session, candidate.state.digest)

        def complete(session: Session, generation: LiteLlmGeneration) -> None:
            self.projection_in_session(
                session, generation, state=RoutePublicationState.COMPLETED
            )
            for run_id in sorted(candidate.included):
                run = session.get(RecipeRun, run_id)
                if run is not None:
                    run.version += 1
                if run is not None:
                    run.route_generation = generation.generation
                    run.route_digest = generation.route_digest
                    run.route_error = None
                    run.updated_at = self._clock()

        return _Publication(
            claim=claim,
            effect=lambda: self._publish(candidate),
            complete=complete,
        )
    return False


def _maintain_empty_routes(
    self: RecipeRouteService, session: Session, served: ServedModelInfo
) -> bool | _Publication:
    candidate = self.candidate_in_session(
        session,
        include_run_id=None,
        exclude_run_ids=frozenset(),
        lock=True,
        served=served,
    )
    if candidate.included or candidate.endpoints or candidate.state.aliases:
        return False
    owner = session.get(RoutePublicationOwner, 1)
    publication = session.get(RoutePublication, RECIPE_ROUTE_AUTHORITY_ID)
    current_digest = publication.plan_digest if publication is not None else None
    if candidate.state.switching:
        durable_current = (
            owner is not None
            and owner.authority_id == RECIPE_ROUTE_AUTHORITY_ID
            and publication is not None
            and publication.state == RoutePublicationState.COMPLETED
            and publication.generation == owner.owner_generation
            and not served.unreadable
            and self._publisher.active_marker_digest()
            == publication.activation_marker_digest
        )
        if durable_current and current_digest == candidate.state.digest:
            return False
        claim = self._claim_in_session(session, candidate.state.digest)

        def complete(session: Session, generation: LiteLlmGeneration) -> None:
            self.projection_in_session(
                session, generation, state=RoutePublicationState.COMPLETED
            )

        return _Publication(
            claim=claim,
            effect=lambda: self._publish(candidate),
            complete=complete,
        )
    if (
        owner is not None
        and owner.authority_id == RECIPE_ROUTE_AUTHORITY_ID
        and publication is not None
        and publication.state == RoutePublicationState.COMPLETED
        and publication.generation == owner.owner_generation
    ):
        # The live bundle still lists models although no run is published:
        # a lifecycle path withdrew the last route only in the database.
        return self._withdrawal_publication(
            session, self.prepare_withdrawal_in_session(session, frozenset(), served)
        )
    return False

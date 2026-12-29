"""Distributed recovery: coordinator concerns."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import or_, select, true
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.failure_evidence import FailureDiagnostics
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
)
from vonk_agent_protocol.state_machines import RunState
from vonk_control.distributed_recovery.authority import (
    _enqueue_recovery_stop,
    _recovery_authority,
)
from vonk_control.distributed_recovery.common import (
    _DAMAGED,
    _MISMATCH,
    _MISSING,
    _RECOVERY_COOLDOWN_SECONDS,
    _advance_recovery_check,
    _aware,
    _encode_phases,
    _parent,
    _proves_singleton_restart,
    _RecoveryDependencyPending,
    _RecoveryJobQueue,
    _RecoveryRoutes,
    _RecoveryRunStops,
    _schedule_recovery_wait,
    _settle_unrecoverable,
    _superseded,
    _unchanged_unreadable,
    _unproven,
    _unreadable_run_ids,
    _wait_for_plan_change,
    release_inactive_run_claims_in_session,
    settle_observed_absent_runs_in_session,
)
from vonk_control.distributed_recovery.lifecycle import DistributedLifecycleError
from vonk_control.distributed_recovery.run_reaper import (
    RunEndings,
    end_orphaned_runs_in_session,
)
from vonk_control.distributed_recovery.singleton import _singleton_recovery_authority
from vonk_control.failures.classification import is_definite
from vonk_control.fleet_projection.memory_fragmentation import (
    host_memory_fragmented,
)
from vonk_control.inventory.repository import latest_host_settings
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import DistributedRecoveryMarker
from vonk_control.lifecycle.evidence import BookkeepingReason, Residue
from vonk_control.logging import log_event
from vonk_control.models.execution import RecipeRun, RunNode
from vonk_control.models.jobs import Job
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    parse_stored_run_plan,
    run_plan_document,
)
from vonk_control.recipe_operations.start_payloads import (
    validate_distributed_start_timeout_seconds,
)
from vonk_control.recovery_policy import DISTRIBUTED_RECOVERY
from vonk_control.runs.route_transitions import withdraw_route
from vonk_control.runs.states import STOPPABLE_RUN_STATES
from vonk_control.stored.states import RouteHold
from vonk_control.waits.persisted import read_wait, schedule_wait

_LOGGER = logging.getLogger(__name__)


def _guard_stopped_rank(failed: tuple[RunNode, ...]) -> RunNode | None:
    """The first failed rank the host memory guard stopped, if any.

    Diagnostics that do not parse are absent: the ordinary recovery runs.
    """

    for node in failed:
        if node.observation_failure_diagnostics is None:
            continue
        try:
            diagnostics = FailureDiagnostics.model_validate(
                node.observation_failure_diagnostics
            )
        except ValueError:
            continue
        if diagnostics.host_memory_exhausted:
            return node
    return None


class DistributedRecoveryCoordinator:
    """Queue one durable, bounded stop/start recovery for a failed exact rank set."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        routes: _RecoveryRoutes,
        agent_jobs: _RecoveryJobQueue,
        clock: Callable[[], datetime],
        recovery_run_stops: _RecoveryRunStops | None = None,
        run_endings: RunEndings | None = None,
        start_timeout_seconds: int = 3600,
    ) -> None:
        self._sessions = sessions
        self._routes = routes
        self._agent_jobs = agent_jobs
        self._clock = clock
        self._recovery_run_stops = recovery_run_stops
        self._run_endings = run_endings
        self._start_timeout_seconds = validate_distributed_start_timeout_seconds(
            start_timeout_seconds
        )

    def tick(self, run_id: str | None = None) -> bool:
        try:
            return self._tick(run_id)
        except Exception as error:
            # A held route publication owner, a withdrawal that is not
            # observable yet, a busy database: a wait, not a failure. Nothing
            # was decided; the next tick observes again.  Anything else is
            # the worker's to report.
            if is_definite(error):
                raise
            log_event(
                _LOGGER,
                "recipe.recovery.route_owner_wait",
                service="control-routes",
                reason=str(error),
            )
            return False

    def _tick(self, run_id: str | None = None) -> bool:
        now = _aware(self._clock())
        # Claim, effect, conditional completion: the routes of runs about to be
        # recovered or settled are withdrawn with no transaction open, and the
        # transaction below acts on a run only while that withdrawal is
        # complete. A crash in between resumes here, from the durable intent.
        withdrawn = self._withdraw_routes(now, run_id)
        # After the withdrawal, before any transaction: the bundle is read from
        # disk, never under row locks.
        served = self._routes.served_model_info()

        def decide(session: Session) -> tuple[bool, bool]:
            queued = False
            worked = withdrawn
            worked = self._settle_unreadable_runs(session, now, run_id) or worked
            candidates = tuple(
                session.scalars(
                    select(RecipeRun)
                    .where(RecipeRun.id == run_id if run_id is not None else true())
                    .where(
                        RecipeRun.state == RunState.RUNNING,
                        or_(
                            RecipeRun.next_action_at.is_(None),
                            RecipeRun.next_action_at <= now,
                        ),
                    )
                    .order_by(RecipeRun.created_at, RecipeRun.id)
                )
            )
            for run in candidates:
                failed = tuple(
                    session.scalars(
                        select(RunNode)
                        .where(
                            RunNode.run_id == run.id, RunNode.state == RunState.FAILED
                        )
                        .order_by(RunNode.rank)
                    )
                )
                if not failed:
                    continue
                run_nodes = tuple(
                    session.scalars(
                        select(RunNode)
                        .where(RunNode.run_id == run.id)
                        .order_by(RunNode.rank)
                    )
                )
                singleton = len(run_nodes) == 1
                if not self._routes.withdrawal_complete_in_session(
                    session, frozenset({run.id}), served
                ):
                    continue  # withdrawn first on the next tick
                if self._active_recovery(session, run.id):
                    continue
                if _superseded(session, run, run_nodes):
                    _settle_unrecoverable(
                        run,
                        run_nodes,
                        "a newer workload intent owns this run's Sparks; it is "
                        "settled instead of recovered",
                        now,
                    )
                    worked = True
                    continue
                if _unchanged_unreadable(run):
                    worked = _wait_for_plan_change(run, now) or worked
                    continue
                try:
                    run_plan = parse_stored_run_plan(run.plan)
                except RecipeExecutionContractError:
                    worked = _wait_for_plan_change(run, now) or worked
                    continue
                if run_plan.execution_mode == "one-shot-jobs":
                    _settle_unrecoverable(
                        run,
                        run_nodes,
                        "automatic recovery stopped because a one-shot job may "
                        "have completed external effects before its result was "
                        "lost; verify those effects, then submit a new authorized run",
                        now,
                    )
                    worked = True
                    continue
                guarded = _guard_stopped_rank(failed)
                if guarded is not None and host_memory_fragmented(
                    latest_host_settings(session, (guarded.node_id,)).get(
                        guarded.node_id
                    )
                ):
                    # An exit on a Spark reporting fragmented memory is host
                    # state, not a recipe strike: let ordinary recovery handle
                    # it instead of settling the run as unrecoverable.
                    guarded = None
                if guarded is not None:
                    # The host memory guard stopped this run on hardware: an
                    # observed failure of this recipe at these settings, not a
                    # fault to relaunch into again. A new request or recipe
                    # revision is a new run and is tried afresh.
                    _settle_unrecoverable(
                        run,
                        run_nodes,
                        f"the host memory guard stopped rank {guarded.rank}: it "
                        "ran out of memory on hardware; it is not relaunched "
                        "until its request or recipe changes",
                        now,
                    )
                    worked = True
                    continue
                if DISTRIBUTED_RECOVERY.exhausted(run.recovery_attempts):
                    # Issued recoveries that keep failing: keep the degraded
                    # reason visible during a finite cooldown, then start a fresh
                    # retry window automatically.  A wait never gets here: it
                    # spends no attempt.
                    run.route_error = (
                        "recovery is degraded after "
                        f"{run.recovery_attempts} attempts; automatic "
                        "recovery will resume after a five minute cooldown"
                    )
                    schedule_wait(
                        run, now + timedelta(seconds=_RECOVERY_COOLDOWN_SECONDS)
                    )
                    run.updated_at = now
                    run.recovery_attempts = 0
                    worked = True
                    continue
                if singleton and not _proves_singleton_restart(run, run_nodes[0], now):
                    worked = (
                        _schedule_recovery_wait(
                            run,
                            "singleton recovery waits for a fresh exact "
                            "absence or request-stall observation",
                            now,
                        )
                        or worked
                    )
                    continue
                try:
                    if singleton:
                        authority = _singleton_recovery_authority(
                            session,
                            run,
                            run_nodes[0],
                            now,
                            next_run_generation=run.run_generation + 1,
                            start_timeout_seconds=self._start_timeout_seconds,
                        )
                    else:
                        previous_run_generation = run.run_generation
                        previous_observations = tuple(
                            (
                                node.observed_run_generation,
                                node.observation_process_running,
                                node.observation_observed_at,
                                node.observation_received_at,
                                node.observation_endpoint_ready,
                            )
                            for node in run_nodes
                        )
                        run.run_generation += 1
                        run_plan = run_plan.model_copy(
                            update={"run_generation": run.run_generation}
                        )
                        run.plan = run_plan_document(run_plan)
                        for node in run_nodes:
                            node.observed_run_generation = None
                            node.observation_process_running = None
                            node.observation_failure_diagnostics = None
                            node.observation_observed_at = None
                            node.observation_received_at = None
                            node.observation_endpoint_ready = None
                        try:
                            authority = _recovery_authority(
                                session,
                                run,
                                now,
                                failed[0].rank,
                                stop_run_generation=previous_run_generation,
                                start_timeout_seconds=self._start_timeout_seconds,
                            )
                        except _RecoveryDependencyPending:
                            # A pending wait must not outlive this generation
                            # bump: the next attempt still has to stop the
                            # exact Start payloads of the running generation.
                            run.run_generation = previous_run_generation
                            run_plan = run_plan.model_copy(
                                update={"run_generation": previous_run_generation}
                            )
                            run.plan = run_plan_document(run_plan)
                            for node, observation in zip(
                                run_nodes, previous_observations, strict=False
                            ):
                                (
                                    node.observed_run_generation,
                                    node.observation_process_running,
                                    node.observation_observed_at,
                                    node.observation_received_at,
                                    node.observation_endpoint_ready,
                                ) = observation
                            raise
                    if authority is None:
                        authority = _unproven(
                            run.id,
                            _MISMATCH,
                            "accepted run has no automatic recovery authority",
                        )
                    if isinstance(authority, Residue):
                        _settle_unrecoverable(run, run_nodes, authority.note, now)
                        worked = True
                        continue
                    if singleton:
                        singleton_generation = run.run_generation
                        singleton_observation = (
                            run_nodes[0].observed_run_generation,
                            run_nodes[0].observation_process_running,
                            run_nodes[0].observation_observed_at,
                            run_nodes[0].observation_received_at,
                            run_nodes[0].observation_endpoint_ready,
                        )
                        run.run_generation += 1
                        run_plan = run_plan.model_copy(
                            update={"run_generation": run.run_generation}
                        )
                        run.plan = run_plan_document(run_plan)
                        run_nodes[0].observed_run_generation = None
                        run_nodes[0].observation_process_running = None
                        run_nodes[0].observation_failure_diagnostics = None
                        run_nodes[0].observation_observed_at = None
                        run_nodes[0].observation_received_at = None
                        run_nodes[0].observation_endpoint_ready = None
                        if self._recovery_run_stops is None:
                            unowned = _unproven(
                                run.id,
                                _MISSING,
                                "singleton recovery Stop owner is unavailable",
                            )
                            _settle_unrecoverable(run, run_nodes, unowned.note, now)
                            worked = True
                            continue
                        deadline = authority.deadline
                        start_phases = authority.start_phases
                        workload_intent_ordinal = authority.workload_intent_ordinal
                        if (
                            not start_phases
                            or type(workload_intent_ordinal) is not int
                            or workload_intent_ordinal < 1
                        ):
                            malformed = _unproven(
                                run.id,
                                _DAMAGED,
                                "singleton recovery authority is invalid",
                            )
                            _settle_unrecoverable(run, run_nodes, malformed.note, now)
                            worked = True
                            continue
                        recovery_context = DistributedRecoveryMarker(
                            schema_version=1,
                            failed_rank=0,
                            deadline=deadline,
                            start_phases=_encode_phases(start_phases),
                        )
                        job = self._recovery_run_stops.queue_recovery_stop_in_session(
                            session,
                            run.id,
                            recovery_context=recovery_context,
                            workload_intent_ordinal=workload_intent_ordinal,
                            now=now,
                        )
                        if isinstance(job, Residue):
                            # The owner retired the damage as unknown: a scope
                            # that is not current yet is retried on the next
                            # pass, anything else is settled for this run only.
                            if job.reason is BookkeepingReason.EVIDENCE_UNAVAILABLE:
                                # Nothing was queued: the generation bump waits too.
                                run.run_generation = singleton_generation
                                run_plan = run_plan.model_copy(
                                    update={"run_generation": singleton_generation}
                                )
                                run.plan = run_plan_document(run_plan)
                                (
                                    run_nodes[0].observed_run_generation,
                                    run_nodes[0].observation_process_running,
                                    run_nodes[0].observation_observed_at,
                                    run_nodes[0].observation_received_at,
                                    run_nodes[0].observation_endpoint_ready,
                                ) = singleton_observation
                            else:
                                _settle_unrecoverable(run, run_nodes, job.note, now)
                                worked = True
                            continue
                    else:
                        job = _enqueue_recovery_stop(
                            session,
                            self._agent_jobs,
                            run,
                            authority,
                            failed_rank=failed[0].rank,
                            now=now,
                        )
                        if isinstance(job, Residue):
                            _settle_unrecoverable(run, run_nodes, job.note, now)
                            worked = True
                            continue
                except _RecoveryDependencyPending as pending:
                    worked = _schedule_recovery_wait(run, str(pending), now) or worked
                    continue
                except DistributedLifecycleError as error:
                    _settle_unrecoverable(run, run_nodes, str(error), now)
                    worked = True
                    continue
                withdraw_route(run)
                run.route_error = f"distributed recovery queued: {job.id}"
                _advance_recovery_check(run, Disposition.OBSERVE, now)
                run.updated_at = now
                queued = True
                worked = True
                break
            if self._run_endings is not None and run_id is None:
                reaped, reaped_stop = end_orphaned_runs_in_session(
                    session, self._run_endings, now
                )
                worked = reaped or worked
                queued = reaped_stop or queued
            worked = settle_observed_absent_runs_in_session(session, now) or worked
            worked = release_inactive_run_claims_in_session(session, now) or worked
            return worked, queued

        worked, queued = self._routes.decide_publication(decide)
        if queued:
            self._agent_jobs.notify_available()
        return worked

    def _withdraw_routes(self, now: datetime, run_id: str | None = None) -> bool:
        """Withdraw the routes of runs this pass may recover or settle."""

        served = self._routes.served_model_info()

        def decide(session: Session) -> frozenset[str]:
            candidates = {
                *session.scalars(
                    select(RecipeRun.id)
                    .where(RecipeRun.id == run_id if run_id is not None else true())
                    .where(
                        RecipeRun.state == RunState.RUNNING,
                        or_(
                            RecipeRun.next_action_at.is_(None),
                            RecipeRun.next_action_at <= now,
                        ),
                        select(RunNode.run_id)
                        .where(
                            RunNode.run_id == RecipeRun.id,
                            RunNode.state == RunState.FAILED,
                        )
                        .exists(),
                    )
                    .order_by(RecipeRun.created_at, RecipeRun.id)
                ),
            }
            return frozenset(
                run_id
                for run_id in sorted(candidates)
                if not self._routes.withdrawal_complete_in_session(
                    session, frozenset({run_id}), served
                )
            )

        pending = self._routes.decide_publication(decide)
        if not pending:
            return False
        self._routes.withdraw_runs(pending, hold=RouteHold.HEALTH_RECOVERY)
        return True

    def _settle_unreadable_runs(
        self, session: Session, now: datetime, only_id: str | None = None
    ) -> bool:
        """Retain exact live ownership when its historical plan is unreadable.

        Plan projection failure does not prove that a workload exited. Durable
        run/node identity still permits exact observation and authorized Stop;
        claims remain until that effect is confirmed.
        """

        changed = False
        for run_id in _unreadable_run_ids(session, only_id):
            run = session.get(RecipeRun, run_id)
            if run is None or run.state not in STOPPABLE_RUN_STATES:
                continue
            previous = read_wait(run)
            if (
                previous is not None
                and previous.reason == InvalidRequestReason.MALFORMED
                and not _unchanged_unreadable(run)
            ):
                try:
                    parse_stored_run_plan(run.plan)
                except RecipeExecutionContractError:
                    pass  # changed damaged content receives its own evidence below
                else:
                    schedule_wait(run, None)
                    run.route_error = None
                    run.updated_at = now
                    changed = True
                    continue
            changed = _wait_for_plan_change(run, now) or changed
        return changed

    @staticmethod
    def _active_recovery(session: Session, run_id: str) -> bool:
        jobs = session.scalars(
            select(Job).where(
                Job.kind.in_({"recipe.start", "recipe.stop"}),
                Job.state.in_(job_states.IN_FLIGHT),
            )
        )
        for job in jobs:
            payload = _parent(job)
            if (
                not isinstance(payload, Residue)
                and payload.owner_id == run_id
                and payload.recovery is not None
            ):
                return True
        return False

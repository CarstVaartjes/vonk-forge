"""Stop the failed or lost runs of an installation before it is uninstalled.

Such a run is not wanted, but only its Spark can prove the process gone, and
uninstall waits for that proof (the run recorded stopped). Unattended removals
(the storage collector, a fleet model removal) queue the exact Stop first and
uninstall on a later pass.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.state_machines import RunState
from vonk_control.models.execution import RecipeRun
from vonk_control.models.fleet import AgentNode
from vonk_control.recipe_operations.impact_plans import StopPlan

#: Runs nothing wants whose process only a Stop proves gone.
ENDED_UNPROVEN: tuple[RunState, ...] = (RunState.FAILED, RunState.LOST)


class RunStopper(Protocol):
    """The recipe lifecycle's exact Stop, as an unattended removal uses it."""

    def preview_stop(self, run_id: str) -> StopPlan: ...

    def stop(
        self,
        run_id: str,
        *,
        plan_digest: str,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None = None,
    ) -> object: ...


class FailedRunStopRefused(Exception):
    """A failed run's Stop cannot be queued now; the installation stays."""


def stop_failed_runs(
    sessions: sessionmaker[Session],
    lifecycle: RunStopper,
    installation_id: str,
    *,
    actor: str,
    request_id: Callable[[str], str],
) -> bool:
    """Queue the exact Stop of each failed or lost run; whether any was queued.

    The Stop joins the workload intent its Sparks already share, so it
    supersedes no order and costs no recovery; a load admitted since takes a
    newer intent and the Stop is refused. ``request_id`` names each run's Stop
    request (a stable one replays instead of queueing twice).
    """

    with sessions() as session:
        failed = tuple(
            session.scalars(
                select(RecipeRun.id).where(
                    RecipeRun.installation_id == installation_id,
                    RecipeRun.state.in_(ENDED_UNPROVEN),
                )
            )
        )
    for run_id in failed:
        plan = lifecycle.preview_stop(run_id)
        if not plan.allowed:  # a refused plan always names why
            raise FailedRunStopRefused(
                f"failed run stop blocked ({plan.blockers[0].code})"
            )
        with sessions() as session:
            intents = set(
                session.scalars(
                    select(AgentNode.workload_intent_ordinal).where(
                        AgentNode.node_id.in_(plan.target_node_ids)
                    )
                )
            )
        if len(intents) != 1:
            raise FailedRunStopRefused("workload intent differs across its Sparks")
        lifecycle.stop(
            run_id,
            plan_digest=plan.plan_digest,
            actor=actor,
            request_id=request_id(run_id),
            workload_intent_ordinal=intents.pop(),
        )
    return bool(failed)

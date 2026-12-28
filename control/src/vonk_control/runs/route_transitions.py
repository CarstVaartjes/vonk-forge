"""The one owner of a run's route state and of why its route is withdrawn.

Every write of ``RecipeRun.route_state`` goes through this module, so a running
run whose route is withdrawn always carries the ``RouteHold`` whose rule brings
it on. ``route_error`` only says it to a person: nothing decides on its text.
"""

from __future__ import annotations

from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_control.models.execution import RecipeRun
from vonk_control.stored.states import RouteHold


def withdraw_route(run: RecipeRun, hold: RouteHold = RouteHold.HEALTH_RECOVERY) -> None:
    """Withdraw the route; set the run's own state first.

    Only a run that stays running holds its route: any other state is brought on
    by the run's own lifecycle. A running run without a stated hold returns by
    the health rule once its ranks run.
    """

    run.route_state = RouteState.WITHDRAWN
    run.route_hold = hold if run.state == RunState.RUNNING else None
    run.route_failure_input_digest = None


def advance_route(run: RecipeRun, state: RouteState) -> None:
    """Record a route that is awaited, published or refused; nothing holds it."""

    run.route_state = state
    run.route_hold = None
    if state != RouteState.FAILED:
        run.route_failure_input_digest = None


def fail_route(run: RecipeRun, input_digest: str) -> None:
    """Record a deterministic first-publication failure with its exact inputs."""

    advance_route(run, RouteState.FAILED)
    run.route_failure_input_digest = input_digest

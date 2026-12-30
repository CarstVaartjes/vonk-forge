"""Activity for Fleet profiles."""

from __future__ import annotations

from typing import Any
from typing import cast as _typing_cast

from sqlalchemy import case

from vonk_control.fleet_profiles import states as fleet_profile_states
from vonk_control.fleet_profiles.dependencies import _PROFILE_ACTIVITY_ACTIVE_STATES
from vonk_control.models.fleet import FleetProfileApplication


def _profile_activity_pending(state, cancellation_state):
    """One pending predicate for in-memory display and SQL selection."""

    active = (
        state in _PROFILE_ACTIVITY_ACTIVE_STATES
        if isinstance(state, str)
        else state.in_(_PROFILE_ACTIVITY_ACTIVE_STATES)
    )
    if isinstance(cancellation_state, str) or cancellation_state is None:
        return active & fleet_profile_states.cancel_in_flight(cancellation_state)
    return active & cancellation_state.in_(fleet_profile_states.CANCEL_IN_FLIGHT)


def _profile_activity_state(state: str, cancellation_state: str | None) -> str:
    """Project an active application from its cancellation column."""

    if _profile_activity_pending(state, cancellation_state):
        return fleet_profile_states.OBSERVING
    return state


def _profile_activity_state_expression():
    return case(
        (
            _typing_cast(
                Any,
                _profile_activity_pending(
                    FleetProfileApplication.state,
                    FleetProfileApplication.cancellation_state,
                ),
            ),
            fleet_profile_states.OBSERVING,
        ),
        else_=FleetProfileApplication.state,
    )

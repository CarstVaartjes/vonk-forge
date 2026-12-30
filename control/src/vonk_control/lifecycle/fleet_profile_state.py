"""The one transition owner of a profile application's sub-states.

``admission_state`` and ``cancellation_state`` are indexed columns next to the
application's ``state``.  Every writer changes them here, together with the
progress mirror, so a persisted row can never disagree with its JSON copy.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control.fleet_profiles import states as profile_states

if TYPE_CHECKING:
    from vonk_control.fleet_profile_contract.applications import (
        FleetProfileApplicationProgress,
    )
    from vonk_control.models.fleet import FleetProfileApplication


class AdmissionState(StrEnum):
    """How far the application got through admission."""

    NONE = "none"
    PENDING = "pending"
    ADMITTED = "admitted"


class CancellationState(StrEnum):
    """The phase of the application's cancellation intent."""

    NONE = "none"
    OBSERVING = "observing"
    CANCELLED = "cancelled"


ADMISSION_STATE_WORDS = tuple(member.value for member in AdmissionState)
CANCELLATION_STATE_WORDS = tuple(member.value for member in CancellationState)

ADMISSION_EDGES: dict[AdmissionState, frozenset[AdmissionState]] = {
    AdmissionState.NONE: frozenset(
        {AdmissionState.NONE, AdmissionState.PENDING, AdmissionState.ADMITTED}
    ),
    AdmissionState.PENDING: frozenset(
        {AdmissionState.PENDING, AdmissionState.ADMITTED, AdmissionState.NONE}
    ),
    AdmissionState.ADMITTED: frozenset({AdmissionState.ADMITTED}),
}
CANCELLATION_EDGES: dict[CancellationState, frozenset[CancellationState]] = {
    CancellationState.NONE: frozenset(
        {
            CancellationState.NONE,
            CancellationState.OBSERVING,
            CancellationState.CANCELLED,
        }
    ),
    CancellationState.OBSERVING: frozenset(
        {CancellationState.OBSERVING, CancellationState.CANCELLED}
    ),
    CancellationState.CANCELLED: frozenset({CancellationState.CANCELLED}),
}

_LIVE_STATES = frozenset(profile_states.LIVE)
_VALID_STATES = frozenset(
    {
        *profile_states.LIVE,
        *profile_states.words(
            LifecycleState.SUCCEEDED,
            LifecycleState.FAILED,
            LifecycleState.CANCELLED,
            LifecycleState.SUPERSEDED,
        ),
    }
)


def validate_application_substates(
    state: str,
    admission: AdmissionState,
    cancellation: CancellationState,
) -> None:
    """Refuse combinations the application state machine cannot represent."""

    if state not in _VALID_STATES:
        raise ValueError(f"unknown profile application state {state!r}")
    if admission is AdmissionState.PENDING:
        if state != LifecycleState.QUEUED.value:
            raise ValueError(
                "admission_state pending requires application state queued, "
                f"not {state!r}"
            )
        if cancellation is not CancellationState.NONE:
            raise ValueError("admission_state pending requires cancellation_state none")
    if cancellation is CancellationState.OBSERVING:
        if state not in _LIVE_STATES:
            raise ValueError(
                "cancellation_state observing requires a live application state, "
                f"not {state!r}"
            )
        if admission is AdmissionState.PENDING:
            raise ValueError(
                "cancellation_state observing requires admission to have ended"
            )
    if cancellation is CancellationState.CANCELLED:
        if state == LifecycleState.SUCCEEDED.value:
            raise ValueError(
                "cancellation_state cancelled requires an application that did not succeed"
            )
        if admission is AdmissionState.PENDING:
            raise ValueError(
                "cancellation_state cancelled requires admission to have ended"
            )


def _read_substate[E: StrEnum](value: object, enum_type: type[E], default: E) -> E:
    if isinstance(value, enum_type):
        return value
    if value is None:
        return default
    return enum_type(str(value))


def transition_application(
    application: FleetProfileApplication,
    progress: FleetProfileApplicationProgress | None = None,
    *,
    state: str | None = None,
    admission: AdmissionState | None = None,
    cancellation: CancellationState | None = None,
    reset: bool = False,
) -> FleetProfileApplicationProgress | None:
    """Apply and validate one profile application sub-state transition.

    When ``progress`` is given, its ``admission_pending`` and
    ``cancellation.state`` mirrors are rewritten from the column values.
    ``reset=True`` is reserved for ``FleetProfileAdapter.reset`` starting a new
    attempt on a retained receipt.
    """

    target_state = application.state if state is None else state

    current_admission = _read_substate(
        application.admission_state, AdmissionState, AdmissionState.NONE
    )
    target_admission = current_admission if admission is None else admission

    current_cancellation = _read_substate(
        application.cancellation_state, CancellationState, CancellationState.NONE
    )
    target_cancellation = current_cancellation if cancellation is None else cancellation

    if not reset:
        if target_admission not in ADMISSION_EDGES[current_admission]:
            raise ValueError(
                "illegal admission_state transition "
                f"{current_admission.value!r} -> {target_admission.value!r}"
            )
        if target_cancellation not in CANCELLATION_EDGES[current_cancellation]:
            raise ValueError(
                "illegal cancellation_state transition "
                f"{current_cancellation.value!r} -> {target_cancellation.value!r}"
            )

    if progress is not None:
        if (
            target_cancellation is CancellationState.NONE
            and progress.cancellation is not None
        ):
            raise ValueError(
                "cancellation_state none requires the progress to carry no cancellation"
            )
        if (
            target_cancellation is not CancellationState.NONE
            and progress.cancellation is None
        ):
            raise ValueError(
                "cancellation_state requires the progress to carry a cancellation intent"
            )

    validate_application_substates(target_state, target_admission, target_cancellation)
    application.state = target_state
    application.admission_state = target_admission.value
    application.cancellation_state = target_cancellation.value
    if progress is not None:
        progress.admission_pending = target_admission is AdmissionState.PENDING
        if progress.cancellation is not None:
            progress.cancellation.state = LifecycleState(target_cancellation.value)
        application.progress = progress.model_dump(mode="json")
    return progress

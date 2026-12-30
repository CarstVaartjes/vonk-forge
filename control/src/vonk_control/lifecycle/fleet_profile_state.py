"""The one transition owner of a profile application's sub-states.

``admission_state`` and ``cancellation_state`` are indexed columns next to the
application's ``state``.  Every writer changes them here, together with the
progress mirror, so a persisted row can never disagree with its JSON copy.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState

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

_LIVE_STATES = frozenset(
    {
        LifecycleState.QUEUED.value,
        LifecycleState.RUNNING.value,
        LifecycleState.BACKOFF.value,
    }
)
_VALID_STATES = frozenset(
    {
        *_LIVE_STATES,
        LifecycleState.SUCCEEDED.value,
        LifecycleState.FAILED.value,
        LifecycleState.CANCELLED.value,
        LifecycleState.SUPERSEDED.value,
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


def transition_application(
    application: FleetProfileApplication,
    progress: FleetProfileApplicationProgress | None = None,
    *,
    state: str | None = None,
    admission: AdmissionState | None = None,
    cancellation: CancellationState | None = None,
) -> FleetProfileApplicationProgress | None:
    """Apply and validate one profile application sub-state transition.

    When ``progress`` is given, its ``admission_pending`` and
    ``cancellation.state`` mirrors are rewritten from the column values.  A row
    constructed with the column defaults still derives a pending/observing
    value from the progress document, which also adopts rows written before the
    columns existed.
    """

    target_state = application.state if state is None else state

    raw_admission = application.admission_state
    if admission is not None:
        target_admission = admission
    elif isinstance(raw_admission, AdmissionState):
        target_admission = raw_admission
    elif raw_admission in {None, AdmissionState.NONE.value}:
        if (
            progress is not None
            and progress.admission_pending
            and progress.cancellation is None
        ):
            target_admission = AdmissionState.PENDING
        else:
            target_admission = AdmissionState.NONE
    else:
        target_admission = AdmissionState(raw_admission)

    raw_cancellation = application.cancellation_state
    if cancellation is not None:
        target_cancellation = cancellation
    elif isinstance(raw_cancellation, CancellationState):
        target_cancellation = raw_cancellation
    elif raw_cancellation in {None, CancellationState.NONE.value}:
        if progress is not None and progress.cancellation is not None:
            target_cancellation = CancellationState(str(progress.cancellation.state))
        else:
            target_cancellation = CancellationState.NONE
    else:
        target_cancellation = CancellationState(raw_cancellation)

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

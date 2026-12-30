"""Typed profile application sub-state columns and their one transition owner."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationCancellationIntent,
    FleetProfileApplicationProgress,
)
from vonk_control.lifecycle.fleet_profile_state import (
    AdmissionState,
    CancellationState,
    transition_application,
    validate_application_substates,
)
from vonk_control.models.fleet import FleetProfileApplication


def _application(
    *, state: str = LifecycleState.QUEUED.value
) -> FleetProfileApplication:
    now = datetime.now(UTC)
    return FleetProfileApplication(
        request_key="request-key",
        profile_id="profile-id",
        profile_digest="a" * 64,
        plan_digest="b" * 64,
        state=state,
        plan={},
        progress={},
        actor="operator",
        created_at=now,
        updated_at=now,
    )


def _cancellation() -> FleetProfileApplicationCancellationIntent:
    return FleetProfileApplicationCancellationIntent(
        request_key="00000000-0000-4000-8000-000000000001",
        actor="operator",
        requested_at=datetime.now(UTC),
        cause="operator",
        workload_intent_ordinal=None,
    )


def test_transition_owner_updates_columns_and_progress_mirror() -> None:
    row = _application()
    progress = FleetProfileApplicationProgress()
    assert (
        transition_application(
            row,
            progress,
            state=LifecycleState.QUEUED.value,
            admission=AdmissionState.PENDING,
        )
        is progress
    )
    assert (row.state, row.admission_state, row.cancellation_state) == (
        "queued",
        "pending",
        "none",
    )
    assert progress.admission_pending is True

    transition_application(
        row,
        progress,
        state=LifecycleState.QUEUED.value,
        admission=AdmissionState.ADMITTED,
    )
    assert row.admission_state == "admitted"
    assert progress.admission_pending is False

    progress.cancellation = _cancellation()
    transition_application(
        row,
        progress,
        state=LifecycleState.RUNNING.value,
        cancellation=CancellationState.OBSERVING,
    )
    assert row.cancellation_state == "observing"
    assert progress.cancellation is not None
    assert progress.cancellation.state == "observing"

    transition_application(
        row,
        progress,
        state=LifecycleState.CANCELLED.value,
        cancellation=CancellationState.CANCELLED,
    )
    assert row.cancellation_state == "cancelled"
    assert progress.cancellation.state == "cancelled"


@pytest.mark.parametrize(
    ("state", "admission", "cancellation"),
    [
        (
            LifecycleState.RUNNING.value,
            AdmissionState.PENDING,
            CancellationState.NONE,
        ),
        (
            LifecycleState.QUEUED.value,
            AdmissionState.PENDING,
            CancellationState.OBSERVING,
        ),
        (
            LifecycleState.SUCCEEDED.value,
            AdmissionState.ADMITTED,
            CancellationState.OBSERVING,
        ),
        (
            LifecycleState.SUCCEEDED.value,
            AdmissionState.ADMITTED,
            CancellationState.CANCELLED,
        ),
        (
            LifecycleState.FAILED.value,
            AdmissionState.PENDING,
            CancellationState.NONE,
        ),
    ],
)
def test_illegal_substate_combinations_are_rejected(
    state: str, admission: AdmissionState, cancellation: CancellationState
) -> None:
    with pytest.raises(ValueError):
        validate_application_substates(state, admission, cancellation)


def test_transition_rejects_without_mutating_the_row() -> None:
    row = _application(state=LifecycleState.RUNNING.value)
    progress = FleetProfileApplicationProgress(admission_pending=True)
    row.admission_state = "admitted"
    row.cancellation_state = "none"
    before = (row.state, row.admission_state, row.cancellation_state)

    with pytest.raises(ValueError):
        transition_application(
            row,
            progress,
            state=LifecycleState.RUNNING.value,
            admission=AdmissionState.PENDING,
        )
    assert (row.state, row.admission_state, row.cancellation_state) == before


def test_cancellation_column_requires_an_intent_in_progress() -> None:
    row = _application(state=LifecycleState.RUNNING.value)
    row.admission_state = "admitted"
    row.cancellation_state = "none"
    progress = FleetProfileApplicationProgress()
    with pytest.raises(ValueError):
        transition_application(
            row,
            progress,
            state=LifecycleState.RUNNING.value,
            cancellation=CancellationState.OBSERVING,
        )
    assert row.cancellation_state == "none"


def test_illegal_substate_edges_are_rejected_unless_reset() -> None:
    admitted = _application(state=LifecycleState.QUEUED.value)
    admitted.admission_state = AdmissionState.ADMITTED.value
    admitted.cancellation_state = CancellationState.NONE.value
    with pytest.raises(ValueError, match="illegal admission_state transition"):
        transition_application(
            admitted,
            FleetProfileApplicationProgress(),
            state=LifecycleState.QUEUED.value,
            admission=AdmissionState.PENDING,
        )

    cancelled = _application(state=LifecycleState.RUNNING.value)
    cancelled.admission_state = AdmissionState.ADMITTED.value
    cancelled.cancellation_state = CancellationState.CANCELLED.value
    progress = FleetProfileApplicationProgress(cancellation=_cancellation())
    with pytest.raises(ValueError, match="illegal cancellation_state transition"):
        transition_application(
            cancelled,
            progress,
            state=LifecycleState.RUNNING.value,
            cancellation=CancellationState.OBSERVING,
        )

    # Explicit reset starts a fresh attempt cleanly.
    transition_application(
        cancelled,
        FleetProfileApplicationProgress(),
        state=LifecycleState.QUEUED.value,
        admission=AdmissionState.ADMITTED,
        cancellation=CancellationState.NONE,
        reset=True,
    )
    assert (
        cancelled.state,
        cancelled.admission_state,
        cancelled.cancellation_state,
    ) == (
        "queued",
        "admitted",
        "none",
    )

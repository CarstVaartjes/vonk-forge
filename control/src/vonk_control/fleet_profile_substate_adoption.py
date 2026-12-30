"""Backfill profile-application sub-state columns from legacy progress JSON."""

from __future__ import annotations

from sqlalchemy.engine import Connection

from vonk_control.lifecycle.fleet_profile_state import (
    AdmissionState,
    CancellationState,
)

_TABLE = "fleet_profile_applications"


def adopt_profile_application_substates(
    connection: Connection, added_columns: set[str]
) -> None:
    """Fill newly added sub-state columns from the stored progress document.

    Runs only for columns added during this startup reconciliation; an explicit
    column value written by a current Controller is never overwritten.
    """

    added = added_columns & {"admission_state", "cancellation_state"}
    if not added:
        return
    if connection.dialect.name == "postgresql":
        admission = (
            "CASE WHEN state = 'queued' "
            "AND (progress::jsonb -> 'admission_pending') = 'true'::jsonb "
            "AND COALESCE(progress::jsonb #>> '{cancellation,state}', '') "
            f"NOT IN ('{CancellationState.OBSERVING.value}', '{CancellationState.CANCELLED.value}') "
            f"THEN '{AdmissionState.PENDING.value}' "
            f"ELSE '{AdmissionState.ADMITTED.value}' END"
        )
        cancellation = (
            "CASE "
            "WHEN state <> 'succeeded' "
            "AND progress::jsonb #>> '{cancellation,state}' = "
            f"'{CancellationState.CANCELLED.value}' "
            f"THEN '{CancellationState.CANCELLED.value}' "
            "WHEN state IN ('queued', 'running', 'backoff') "
            "AND progress::jsonb #>> '{cancellation,state}' = "
            f"'{CancellationState.OBSERVING.value}' "
            f"THEN '{CancellationState.OBSERVING.value}' "
            f"ELSE '{CancellationState.NONE.value}' END"
        )
    elif connection.dialect.name == "sqlite":
        admission = (
            "CASE WHEN state = 'queued' AND progress IS NOT NULL AND "
            "json_valid(progress) AND "
            "json_type(progress, '$.admission_pending') = 'true' AND "
            "COALESCE(json_extract(progress, '$.cancellation.state'), '') "
            f"NOT IN ('{CancellationState.OBSERVING.value}', '{CancellationState.CANCELLED.value}') "
            f"THEN '{AdmissionState.PENDING.value}' "
            f"ELSE '{AdmissionState.ADMITTED.value}' END"
        )
        cancellation = (
            "CASE WHEN state <> 'succeeded' AND progress IS NOT NULL "
            "AND json_valid(progress) "
            f"AND json_extract(progress, '$.cancellation.state') = "
            f"'{CancellationState.CANCELLED.value}' "
            f"THEN '{CancellationState.CANCELLED.value}' "
            "WHEN state IN ('queued', 'running', 'backoff') "
            "AND progress IS NOT NULL AND json_valid(progress) "
            f"AND json_extract(progress, '$.cancellation.state') = "
            f"'{CancellationState.OBSERVING.value}' "
            f"THEN '{CancellationState.OBSERVING.value}' "
            f"ELSE '{CancellationState.NONE.value}' END"
        )
    else:
        raise RuntimeError(
            f"unsupported dialect for profile application backfill: {connection.dialect.name}"
        )
    assignments = []
    if "admission_state" in added:
        assignments.append(f"admission_state = {admission}")
    if "cancellation_state" in added:
        assignments.append(f"cancellation_state = {cancellation}")
    connection.exec_driver_sql(
        f"UPDATE {_TABLE} SET {', '.join(assignments)}"  # noqa: S608 -- fixed identifiers and enum literals only
    )

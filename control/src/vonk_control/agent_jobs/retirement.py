"""Automatic capacity release for the node-scoped queue."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.state_machines import ReservationState
from vonk_control.models.execution import ResourceReservation


def release_owned_reservations_in_session(
    session: Session, owner_kind: str, owner_id: str, now: datetime
) -> None:
    """Release every active resource reservation an operation owner holds."""

    for reservation in session.scalars(
        select(ResourceReservation).where(
            ResourceReservation.owner_kind == owner_kind,
            ResourceReservation.owner_id == owner_id,
            ResourceReservation.state == ReservationState.ACTIVE,
        )
    ):
        reservation.state = ReservationState.RELEASED
        reservation.released_at = now

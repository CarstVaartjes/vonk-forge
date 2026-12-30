"""PostgreSQL concurrency checks for L10 conditional updates."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.orm import sessionmaker

from vonk_control.distributed_recovery.common import (
    settle_observed_absent_runs_in_session,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileInput
from vonk_control.fleet_profiles.contracts import FleetProfileRevisionConflict
from vonk_control.fleet_profiles.saved_profiles import FleetProfileService
from vonk_control.model_primitives import Base
from vonk_control.models.fleet import FleetProfile

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


class _TestProfileService(FleetProfileService):
    def __init__(self, sessions) -> None:
        self._sessions = sessions
        self._clock = lambda: NOW

    def _validated_assignments(self, _session, assignments):
        return list(assignments), []

    def _view(self, _session, row: FleetProfile, *, observe: bool):
        del observe
        return row


def test_saved_profile_conditional_update_on_postgres_without_for_update(
    postgres_engine,
) -> None:
    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    profile = FleetProfile(
        id=str(uuid4()),
        number=1,
        revision=1,
        name="Alpha",
        description="",
        installation_policy="keep-cached",
        assignments=[],
        labels={},
        favorite=False,
        created_by="operator",
        created_at=NOW,
        updated_at=NOW,
    )
    with sessions.begin() as session:
        session.add(profile)

    for_update: list[str] = []

    def capture(_conn, _cursor, statement: str, *_args) -> None:
        if "FOR UPDATE" in statement.upper():
            for_update.append(statement)

    event.listen(postgres_engine, "before_cursor_execute", capture)
    try:
        service = _TestProfileService(sessions)
        original_validate = service._validated_assignments

        def race_in_second_connection(session, assignments):
            result = original_validate(session, assignments)
            with sessions.begin() as other:
                other.execute(
                    update(FleetProfile)
                    .where(FleetProfile.id == profile.id)
                    .values(
                        revision=2, name="Other", updated_at=NOW + timedelta(seconds=1)
                    )
                )
            return result

        service._validated_assignments = race_in_second_connection  # pyright: ignore[reportAttributeAccessIssue]  # monkeypatch race hook on test subclass
        with pytest.raises(FleetProfileRevisionConflict):
            service.update(
                profile.id,
                FleetProfileInput(
                    name="Winner?",
                    description="",
                    installation_policy="keep-cached",
                    assignments=[],
                    labels={},
                    favorite=False,
                    expected_revision=1,
                ),
                actor="operator",
            )
    finally:
        event.remove(postgres_engine, "before_cursor_execute", capture)

    assert for_update == []
    with sessions() as session:
        stored = session.scalar(
            select(FleetProfile).where(FleetProfile.id == profile.id)
        )
        assert stored is not None
        assert stored.revision == 2
        assert stored.name == "Other"


def test_settle_observed_absent_runs_uses_skip_locked_only_on_postgres(
    postgres_engine,
) -> None:
    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    for_update: list[str] = []

    def capture(_conn, _cursor, statement: str, *_args) -> None:
        if "FOR UPDATE" in statement.upper():
            for_update.append(statement)

    event.listen(postgres_engine, "before_cursor_execute", capture)
    try:
        with sessions.begin() as session:
            assert settle_observed_absent_runs_in_session(session, NOW) is False
    finally:
        event.remove(postgres_engine, "before_cursor_execute", capture)

    assert all("SKIP LOCKED" in sql.upper() for sql in for_update)

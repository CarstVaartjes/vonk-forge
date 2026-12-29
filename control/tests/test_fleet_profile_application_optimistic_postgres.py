"""FleetProfileApplication version fences and contention boundaries."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sqlalchemy.orm.exc import StaleDataError

from vonk_control.db.startup import verify_schema_is_current
from vonk_control.models.fleet import FleetProfileApplication

from .test_fleet_profile_cancel import _application


def test_concurrent_application_writers_raise_stale_data_error(
    tmp_path, postgres_engine
) -> None:
    """An unversioned ORM overwrite must not silently erase a newer writer."""
    sessions, _run_switch, _service, _profile, application, _adapter, _nodes = (
        _application(tmp_path, engine=postgres_engine)
    )
    with sessions() as winner, sessions() as loser:
        first = winner.get(FleetProfileApplication, application.id)
        stale = loser.get(FleetProfileApplication, application.id)
        assert first is not None
        assert stale is not None
        version = first.version
        first.status_reason = "newer reconcile result"
        winner.commit()
        stale.status_reason = "stale overwrite"
        with pytest.raises(StaleDataError):
            loser.commit()
        loser.rollback()
    with sessions() as session:
        stored = session.get(FleetProfileApplication, application.id)
        assert stored is not None
        assert stored.status_reason == "newer reconcile result"
        assert stored.version == version + 1


def test_profile_load_does_not_wait_behind_held_reconcile_tick(
    tmp_path, postgres_engine
) -> None:
    """Advancement holds no claim transaction that blocks a new profile load."""
    sessions, _run_switch, service, profile, application, adapter, _nodes = (
        _application(tmp_path, engine=postgres_engine)
    )
    assert service.tick() is True
    assert service.application(application.id).current_operation_id is not None
    advancing = Event()
    release = Event()
    original_advance = adapter.advance

    def held_advance(operation_id: str, *, session=None):
        assert session is None
        advancing.set()
        assert release.wait(timeout=10)
        return original_advance(operation_id, session=session)

    adapter.advance = held_advance
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(service.tick)
            try:
                assert advancing.wait(timeout=10)
                with ThreadPoolExecutor(max_workers=1) as loader:
                    fresh = loader.submit(
                        service.load,
                        profile.number,
                        request_key=str(uuid.uuid4()),
                        actor="admin",
                    ).result(timeout=10)
                assert fresh.id != application.id
                assert fresh.state in {"queued", "running"}
                assert service.application(application.id).state == "superseded"
                with sessions() as session:
                    superseded = session.get(FleetProfileApplication, application.id)
                    assert superseded is not None
                    superseded_version = superseded.version
                    superseded_progress = superseded.progress
            finally:
                release.set()
            assert worker.result(timeout=10) is False
        with sessions() as session:
            after = session.get(FleetProfileApplication, application.id)
            assert after is not None
            assert after.state == "superseded"
            assert after.version == superseded_version
            assert after.progress == superseded_progress
    finally:
        adapter.advance = original_advance


def test_startup_adopts_version_column_without_changing_application(
    tmp_path, postgres_engine
) -> None:
    """A migrated row defaults to one version without losing its accepted work."""
    sessions, _run_switch, _service, _profile, application, _adapter, _nodes = (
        _application(tmp_path, engine=postgres_engine)
    )
    with sessions() as session:
        before = session.get(FleetProfileApplication, application.id)
        assert before is not None
        identity = (before.state, before.plan_digest, before.progress)
    with postgres_engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE fleet_profile_applications DROP COLUMN version"
        )
        verify_schema_is_current(connection)
    with sessions() as session:
        stored = session.get(FleetProfileApplication, application.id)
        assert stored is not None
        assert stored.version == 1
        assert (stored.state, stored.plan_digest, stored.progress) == identity

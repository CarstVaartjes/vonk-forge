"""FleetProfileApplication version fences and contention boundaries."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_control.db.startup import verify_schema_is_current
from vonk_control.fleet_profile_contract.applications import FleetProfileChildOperation
from vonk_control.fleet_profiles.contracts import (
    FleetProfileAdmissionEffectBusy,
    _SelectedProfileSnapshot,
)
from vonk_control.models.fleet import FleetProfileApplication, FleetProfileSelection
from vonk_control.operations.blockers import make_blocker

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


def _start_arguments(service, profile, application):
    preview = service.preview(profile.id)
    return {
        "application_id": application.id,
        "assignments": tuple(preview.resolved_assignments),
        "scope_node_ids": tuple(preview.scope.node_ids),
        "actor": "admin",
        "request_id": str(uuid.uuid4()),
    }


def test_switch_state_save_yields_when_application_row_is_contended(
    tmp_path, postgres_engine
) -> None:
    """A pending switch-state write must not queue behind another writer."""
    sessions, _run_switch, service, profile, application, adapter, _nodes = (
        _application(tmp_path, engine=postgres_engine)
    )
    arguments = _start_arguments(service, profile, application)
    with sessions() as holder:
        locked = holder.get(
            FleetProfileApplication, application.id, with_for_update=True
        )
        assert locked is not None
        before_version = locked.version
        before_progress = locked.progress
        with pytest.raises(FleetProfileAdmissionEffectBusy):
            adapter.start(**arguments)
        holder.rollback()
    with sessions() as session:
        stored = session.get(FleetProfileApplication, application.id)
        assert stored is not None
        assert stored.version == before_version
        assert stored.progress == before_progress

    issued = adapter.start(**arguments)
    assert isinstance(issued, FleetProfileChildOperation)
    with sessions() as session:
        stored = session.get(FleetProfileApplication, application.id)
        assert stored is not None
        assert stored.progress["switch_adapter"] is not None
        assert stored.version > before_version


def test_switch_state_save_refuses_an_ended_application(
    tmp_path, postgres_engine
) -> None:
    """A late switch-state write never overwrites a terminal profile row."""
    sessions, _run_switch, service, profile, application, adapter, _nodes = (
        _application(tmp_path, engine=postgres_engine)
    )
    arguments = _start_arguments(service, profile, application)
    with sessions.begin() as session:
        row = session.get(FleetProfileApplication, application.id)
        assert row is not None
        row.state = "cancelled"
        before_version = row.version
        before_progress = row.progress
    with pytest.raises(FleetProfileAdmissionEffectBusy):
        adapter.start(**arguments)
    with sessions() as session:
        stored = session.get(FleetProfileApplication, application.id)
        assert stored is not None
        assert stored.state == "cancelled"
        assert stored.version == before_version + 1
        assert stored.progress == before_progress


def test_pending_deferral_yields_when_application_row_is_contended(
    tmp_path, postgres_engine
) -> None:
    """A pending-deferral write yields instead of waiting on the row lock."""
    sessions, _run_switch, service, profile, _application_view, _adapter, _nodes = (
        _application(tmp_path, engine=postgres_engine)
    )
    pending = service._create_pending_application(
        service.preview(profile.id),
        request_key=str(uuid.uuid4()),
        actor="admin",
        operation_kind="fleet-profile.apply",
    )
    with sessions() as holder:
        locked = holder.get(FleetProfileApplication, pending.id, with_for_update=True)
        assert locked is not None
        before_version = locked.version
        before_progress = locked.progress
        view = service._defer_pending_application(
            pending.id, "Waiting on held application row"
        )
        assert view.id == pending.id
        holder.rollback()
    with sessions() as session:
        stored = session.get(FleetProfileApplication, pending.id)
        assert stored is not None
        assert stored.version == before_version
        assert stored.progress == before_progress

    deferred = service._defer_pending_application(
        pending.id, "Waiting without contention"
    )
    assert deferred.id == pending.id
    with sessions() as session:
        stored = session.get(FleetProfileApplication, pending.id)
        assert stored is not None
        assert stored.version == before_version + 1
        assert stored.progress != before_progress


def test_wait_on_selection_yields_when_selection_row_is_contended(
    tmp_path, postgres_engine
) -> None:
    """Background selection wait updates yield instead of blocking on a locked row."""
    sessions, _run_switch, service, profile, application, _adapter, _nodes = (
        _application(tmp_path, engine=postgres_engine)
    )
    now = datetime(2026, 9, 10, 0, 5, tzinfo=UTC)
    with sessions.begin() as session:
        session.add(
            FleetProfileSelection(
                singleton_id=1,
                generation=1,
                profile_id=profile.id,
                profile_revision=profile.revision,
                application_id=application.id,
                roster_digest="a" * 64,
                updated_at=now,
            )
        )
    with sessions() as session:
        selected = service._selected_profile_snapshot(session)
    assert isinstance(selected, _SelectedProfileSnapshot)
    blockers = [make_blocker(ProfileReasonCode.STALE_PLAN, "selection busy")]
    with sessions() as holder:
        locked = holder.get(FleetProfileSelection, 1, with_for_update=True)
        assert locked is not None
        service._wait_on_selection(selected, now + timedelta(seconds=30), blockers, now)
        holder.rollback()
    with sessions() as session:
        stored = session.get(FleetProfileSelection, 1)
        assert stored is not None
        assert stored.next_action_at is None

    service._wait_on_selection(selected, now + timedelta(seconds=30), blockers, now)
    with sessions() as session:
        stored = session.get(FleetProfileSelection, 1)
        assert stored is not None
        assert stored.next_action_at is not None


def test_observe_pending_cancellation_yields_when_application_row_is_contended(
    tmp_path, postgres_engine
) -> None:
    """Background cancellation observation yields instead of waiting on a row lock."""
    sessions, _run_switch, service, profile, application, _adapter, _nodes = (
        _application(tmp_path, engine=postgres_engine)
    )
    now = datetime(2026, 9, 10, 0, 5, tzinfo=UTC)
    service.cancel(
        application.id,
        profile_number=profile.number,
        request_key=str(uuid.uuid4()),
        actor="admin",
    )
    with sessions() as holder:
        locked = holder.get(
            FleetProfileApplication, application.id, with_for_update=True
        )
        assert locked is not None
        before_version = locked.version
        assert service._observe_pending_cancellation(now, application.id) is False
        holder.rollback()
    with sessions() as session:
        stored = session.get(FleetProfileApplication, application.id)
        assert stored is not None
        assert stored.version == before_version

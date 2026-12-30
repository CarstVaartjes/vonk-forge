"""L10 Part 5 conditional updates: contention handling without FOR UPDATE locks."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.contracts import AgentResult
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.runtime import RuntimePreflightCode
from vonk_agent_protocol.state_machines import (
    CertificateRecordState,
    NodeIdentityState,
)
from vonk_control import agent_operation_states as aos
from vonk_control.admission_locking import AdmissionLockBusy
from vonk_control.agent_jobs import supersession
from vonk_control.agent_jobs.contracts import StaleAgentFence
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.agent_upgrades.stored import _stored_package
from vonk_control.evidence_repeats import note_repeat
from vonk_control.failures.classification import disposition
from vonk_control.lifecycle_preflight import LifecyclePreflight
from vonk_control.model_primitives import Base
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.fleet import (
    AgentCertificate,
    AgentNode,
    AgentNodeContact,
)
from vonk_control.models.jobs import ControlProcessHeartbeat, Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.repeated_evidence_contract import RepeatedEvidenceSubject
from vonk_control.stored.json_values import write_guard_mode
from vonk_control.worker.liveness import WorkerHeartbeatRecorder

from .agent_jobs_support import NODE_A, NODE_B, STOP_PAYLOAD, parent
from .recipe_operations_support import NOW, setup_services
from .runtime_identity_support import claim_agent
from .test_agent_upgrades import _rollout
from .test_lifecycle_preflight import _clear


@pytest.fixture(autouse=True)
def _relaxed_payload_guard():
    with write_guard_mode(strict=False):
        yield


def _sqlite_sessions(tmp_path: Path | None = None):
    url = f"sqlite:///{tmp_path / 'p5.db'}" if tmp_path is not None else "sqlite://"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    return engine, sessionmaker(engine, expire_on_commit=False)


def _capture_for_update(engine) -> list[str]:
    captured: list[str] = []

    def _listener(_conn, _cursor, statement, _parameters, _context, _many) -> None:
        if "FOR UPDATE" in statement.upper():
            captured.append(statement)

    event.listen(engine, "before_cursor_execute", _listener)
    return captured


def _seed_node_and_cert(session, node_id: str, serial: str, now: datetime) -> None:
    session.add(
        AgentNode(
            node_id=node_id,
            state=NodeIdentityState.ACTIVE.value,
            workload_intent_ordinal=1,
            contact=AgentNodeContact(last_seen_at=now),
        )
    )
    session.add(
        AgentCertificate(
            serial=serial,
            node_id=node_id,
            fingerprint=("a" if serial.endswith("a") else "b") * 64,
            generation=1,
            state=CertificateRecordState.ACTIVE.value,
            not_before=now - timedelta(hours=1),
            not_after=now + timedelta(hours=1),
        )
    )


def _seed_nodes_and_cert(session, now: datetime) -> None:
    _seed_node_and_cert(session, NODE_A, "serial-a", now)
    _seed_node_and_cert(session, NODE_B, "serial-b", now)


def test_worker_heartbeat_completed_loop_updates_atomically_and_repairs_missing() -> (
    None
):
    """completed_loop increments sequence atomically without FOR UPDATE and repairs a deleted row."""
    engine, sessions = _sqlite_sessions()
    clock = SimpleNamespace(now=NOW)
    instance_id = "1" * 64
    recorder = WorkerHeartbeatRecorder(
        sessions, process_instance_id=instance_id, clock=lambda: clock.now
    )
    captured = _capture_for_update(engine)

    clock.now = NOW + timedelta(seconds=5)
    recorder.record_running_step("step-a", NOW)
    recorder.completed_loop()
    assert captured == []
    with sessions() as session:
        row = session.scalar(select(ControlProcessHeartbeat))
        assert row is not None
        assert row.loop_sequence == 1
        assert row.completed_at == clock.now.replace(tzinfo=None)
        assert row.running_step is None
        assert row.step_started_at is None

    # A deleted heartbeat row is repaired via _register_process_start.
    with sessions.begin() as session:
        session.execute(delete(ControlProcessHeartbeat))
    recorder.completed_loop()
    with sessions() as session:
        row = session.scalar(select(ControlProcessHeartbeat))
        assert row is not None
        assert row.loop_sequence == 0
        assert row.completed_at is None


def test_record_boundary_refusal_returns_false_on_concurrent_reason_change(
    tmp_path: Path,
) -> None:
    """record_boundary_refusal yields False instead of clobbering a concurrent status_reason."""
    engine, sessions = _sqlite_sessions(tmp_path)
    clock = SimpleNamespace(now=NOW)
    with sessions.begin() as session:
        _seed_nodes_and_cert(session, clock.now)
    service = AgentJobService(sessions, clock=lambda: clock.now)
    job = parent(sessions, clock)
    service.enqueue(job.id, NODE_A, "recipe.stop", "a" * 64, STOP_PAYLOAD)
    claim = claim_agent(service, NODE_A, "serial-a")
    assert claim is not None

    flipped: list[bool] = []

    def _race(conn, _cursor, statement, _parameters, _context, _many) -> None:
        if (
            not flipped
            and "UPDATE agent_operations" in statement
            and "status_reason" in statement
        ):
            flipped.append(True)
            conn.execute(
                update(AgentOperation)
                .where(AgentOperation.parent_job_id == job.id)
                .values(status_reason="concurrent-domain-reason")
            )

    event.listen(engine, "before_cursor_execute", _race)
    try:
        wrote = service.record_boundary_refusal(
            claim.fence, boundary="heartbeat", check="stale-attempt"
        )
    finally:
        event.remove(engine, "before_cursor_execute", _race)

    assert flipped == [True]
    assert wrote is False
    with sessions() as session:
        op = session.scalar(
            select(AgentOperation).where(AgentOperation.parent_job_id == job.id)
        )
        assert op is not None
        assert op.status_reason == "concurrent-domain-reason"


def test_supersession_raises_busy_when_child_changes_concurrently(
    tmp_path: Path,
) -> None:
    """_claim_children_by_parent raises AdmissionLockBusy on rowcount == 0."""
    engine, sessions = _sqlite_sessions(tmp_path)
    clock = SimpleNamespace(now=NOW)
    with sessions.begin() as session:
        _seed_nodes_and_cert(session, clock.now)
    service = AgentJobService(sessions, clock=lambda: clock.now)
    job = parent(sessions, clock)
    op = service.enqueue(job.id, NODE_A, "recipe.stop", "a" * 64, STOP_PAYLOAD)

    flipped: list[bool] = []

    def _race(conn, _cursor, statement, _parameters, _context, _many) -> None:
        if (
            not flipped
            and "UPDATE agent_operations" in statement
            and "WHERE agent_operations.id" in statement
        ):
            flipped.append(True)
            conn.execute(
                update(AgentOperation)
                .where(AgentOperation.id == op.id)
                .values(state=LifecycleState.RUNNING.value, current_attempt=1)
            )

    event.listen(engine, "before_cursor_execute", _race)
    try:
        with pytest.raises(AdmissionLockBusy), sessions.begin() as session:
            supersession._claim_children_by_parent(session, [job.id])
    finally:
        event.remove(engine, "before_cursor_execute", _race)

    assert flipped == [True]


def test_active_raises_stale_fence_on_concurrent_attempt_transition(
    tmp_path: Path,
) -> None:
    """_active uses conditional UPDATEs and rejects a concurrently ended attempt."""
    engine, sessions = _sqlite_sessions(tmp_path)
    clock = SimpleNamespace(now=NOW)
    with sessions.begin() as session:
        _seed_nodes_and_cert(session, clock.now)
    service = AgentJobService(sessions, clock=lambda: clock.now)
    job = parent(sessions, clock)
    service.enqueue(job.id, NODE_A, "recipe.stop", "a" * 64, STOP_PAYLOAD)
    claim = claim_agent(service, NODE_A, "serial-a")
    assert claim is not None

    flipped: list[bool] = []

    def _race(conn, _cursor, statement, _parameters, _context, _many) -> None:
        if (
            not flipped
            and "UPDATE agent_operation_attempts" in statement
            and "WHERE agent_operation_attempts.id" in statement
        ):
            flipped.append(True)
            conn.execute(
                update(AgentOperationAttempt)
                .where(AgentOperationAttempt.fence == claim.fence)
                .values(state=LifecycleState.FAILED.value)
            )

    event.listen(engine, "before_cursor_execute", _race)
    try:
        with pytest.raises(StaleAgentFence), sessions.begin() as session:
            service._active(session, claim.fence)
    finally:
        event.remove(engine, "before_cursor_execute", _race)

    assert flipped == [True]


def test_record_late_result_retries_when_operation_changes_concurrently(
    tmp_path: Path,
) -> None:
    """record_late_result converts a conditional guard miss to UnknownOutcomeError(SCOPE_CHANGED)."""
    engine, sessions = _sqlite_sessions(tmp_path)
    clock = SimpleNamespace(now=NOW)
    with sessions.begin() as session:
        _seed_nodes_and_cert(session, clock.now)
    service = AgentJobService(sessions, clock=lambda: clock.now)
    job = parent(sessions, clock)
    op = service.enqueue(job.id, NODE_A, "recipe.stop", "a" * 64, STOP_PAYLOAD)
    claim = claim_agent(service, NODE_A, "serial-a")
    assert claim is not None
    # Mark the attempt expired so record_late_result accepts it as late evidence.
    with sessions.begin() as session:
        session.execute(
            update(AgentOperationAttempt)
            .where(AgentOperationAttempt.fence == claim.fence)
            .values(lease_deadline=clock.now - timedelta(seconds=5))
        )

    late = AgentResult.model_validate(
        {
            "fence": claim.fence,
            "state": "failed",
            "result": {"status": "failed", "error_code": "recipe_stop_failed"},
        }
    )

    flipped = 0
    in_race = False

    def _race(conn, _cursor, statement, _parameters, _context, _many) -> None:
        nonlocal flipped, in_race
        if (
            not in_race
            and flipped < 2
            and "UPDATE agent_operations" in statement
            and "WHERE agent_operations.id" in statement
        ):
            flipped += 1
            in_race = True
            try:
                conn.execute(
                    update(AgentOperation)
                    .where(AgentOperation.id == op.id)
                    .values(state=aos.OBSERVING if flipped == 1 else aos.BACKOFF)
                )
            finally:
                in_race = False

    event.listen(engine, "before_cursor_execute", _race)
    try:
        with pytest.raises(UnknownOutcomeError) as exc:
            service.record_late_result(late)
    finally:
        event.remove(engine, "before_cursor_execute", _race)

    assert exc.value.typed_reason == WaitReason.SCOPE_CHANGED
    assert flipped == 2


def test_evidence_repeats_retries_on_concurrent_contact_update() -> None:
    """note_repeat retries once on CAS miss so neither contact observation is lost."""
    engine, sessions = _sqlite_sessions()
    with sessions.begin() as session:
        _seed_node_and_cert(session, NODE_A, "serial-a", NOW)

    flipped: list[bool] = []

    def _race(conn, _cursor, statement, _parameters, _context, _many) -> None:
        if (
            not flipped
            and "UPDATE agent_node_contacts" in statement
            and "contact_repeated_evidence" in statement
        ):
            flipped.append(True)
            conn.execute(
                update(AgentNodeContact)
                .where(AgentNodeContact.node_id == NODE_A)
                .values(
                    contact_repeated_evidence=[
                        {
                            "node_id": NODE_A,
                            "subject": RepeatedEvidenceSubject.AGENT_RESULT.value,
                            "code": "other_code",
                            "repeats": 1,
                            "first_at": NOW.isoformat(),
                            "last_at": NOW.isoformat(),
                            "detail": None,
                            "observation_sequence": 0,
                        }
                    ]
                )
            )

    event.listen(engine, "before_cursor_execute", _race)
    try:
        with sessions.begin() as session:
            note_repeat(
                session,
                RepeatedEvidenceSubject.AGENT_RESULT.value,
                NODE_A,
                "first_code",
                now=NOW,
            )
    finally:
        event.remove(engine, "before_cursor_execute", _race)

    assert flipped == [True]
    with sessions() as session:
        contact = session.get(AgentNodeContact, NODE_A)
        assert contact is not None
        assert isinstance(contact.contact_repeated_evidence, list)
        codes = {item.code for item in contact.contact_repeated_evidence}
        assert codes == {"other_code", "first_code"}


def test_agent_upgrade_dispatch_raises_stale_when_node_changes_concurrently(
    tmp_path: Path,
) -> None:
    """DispatchMixin._dispatch raises StaleDataError when AgentNode changes before guard."""
    sessions, _operations, upgrades, job = _rollout(tmp_path, "dispatch-node-race")
    engine = sessions.kw["bind"]

    flipped: list[bool] = []

    def _race(conn, _cursor, statement, _parameters, _context, _many) -> None:
        if (
            not flipped
            and "UPDATE agent_nodes" in statement
            and "WHERE agent_nodes.node_id" in statement
        ):
            flipped.append(True)
            conn.execute(
                update(AgentNode)
                .where(AgentNode.node_id == NODE_A)
                .values(state=NodeIdentityState.RETIRED.value, revoked_at=NOW)
            )

    with sessions.begin() as session:
        parent_job = session.get(Job, job.id)
        assert parent_job is not None
        package = _stored_package(parent_job)
        assert package is not None
        event.listen(engine, "before_cursor_execute", _race)
        try:
            with pytest.raises(StaleDataError):
                upgrades._dispatch(
                    session,
                    parent_job,
                    [],
                    package,
                    [NODE_A],
                    {},
                    [],
                    lock_rows=True,
                )
        finally:
            event.remove(engine, "before_cursor_execute", _race)

    assert flipped == [True]


def test_lifecycle_preflight_returns_revoked_when_node_revoked_before_guard(
    tmp_path: Path,
) -> None:
    """LifecyclePreflight.ensure detects a concurrent revocation instead of enqueueing."""
    sessions, _lifecycle, queue, _, _, nodes = setup_services(tmp_path, nodes=1)
    _clear(sessions)
    engine = sessions.kw["bind"]
    node_id = nodes[0]
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        )
        assert revision is not None
        document = revision.document
    service = LifecyclePreflight(sessions, queue, lambda: NOW, 10)

    flipped: list[bool] = []

    def _race(conn, _cursor, statement, _parameters, _context, _many) -> None:
        if (
            not flipped
            and "UPDATE agent_nodes" in statement
            and "WHERE agent_nodes.node_id" in statement
        ):
            flipped.append(True)
            conn.execute(
                update(AgentNode)
                .where(AgentNode.node_id == node_id)
                .values(state=NodeIdentityState.RETIRED.value, revoked_at=NOW)
            )

    event.listen(engine, "before_cursor_execute", _race)
    try:
        _checkpoint, blocked = service.ensure(
            document=document,
            nodes={node_id: False},
            phase_index=0,
            request_key=str(uuid4()),
            actor="test",
            previous=None,
        )
    finally:
        event.remove(engine, "before_cursor_execute", _race)

    assert flipped == [True]
    assert blocked == RuntimePreflightCode.NODE_REVOKED


def test_lifecycle_preflight_maps_non_revoked_node_change_to_scope_changed(
    tmp_path: Path,
) -> None:
    """A concurrent non-revoked AgentNode.state change maps to UnknownOutcomeError(SCOPE_CHANGED)."""
    sessions, _lifecycle, queue, _, _, nodes = setup_services(tmp_path, nodes=1)
    _clear(sessions)
    engine = sessions.kw["bind"]
    node_id = nodes[0]
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        )
        assert revision is not None
        document = revision.document
    service = LifecyclePreflight(sessions, queue, lambda: NOW, 10)

    flipped: list[bool] = []

    def _race(conn, _cursor, statement, _parameters, _context, _many) -> None:
        if (
            not flipped
            and "UPDATE agent_nodes" in statement
            and "WHERE agent_nodes.node_id" in statement
        ):
            flipped.append(True)
            conn.execute(
                update(AgentNode)
                .where(AgentNode.node_id == node_id)
                .values(state=NodeIdentityState.RETIRED.value, revoked_at=None)
            )

    event.listen(engine, "before_cursor_execute", _race)
    try:
        with pytest.raises(UnknownOutcomeError) as exc:
            service.ensure(
                document=document,
                nodes={node_id: False},
                phase_index=0,
                request_key=str(uuid4()),
                actor="test",
                previous=None,
            )
    finally:
        event.remove(engine, "before_cursor_execute", _race)

    assert flipped == [True]
    assert exc.value.typed_reason == WaitReason.SCOPE_CHANGED


def test_lifecycle_preflight_maps_lock_timeout_to_scope_changed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OperationalError(55P03) during preflight guard maps to UnknownOutcomeError(SCOPE_CHANGED)."""
    sessions, _lifecycle, queue, _, _, nodes = setup_services(tmp_path, nodes=1)
    _clear(sessions)
    node_id = nodes[0]
    with sessions() as session:
        revision = session.scalar(
            select(CatalogDocumentRevision).where(
                CatalogDocumentRevision.kind == "recipe"
            )
        )
        assert revision is not None
        document = revision.document
    service = LifecyclePreflight(sessions, queue, lambda: NOW, 10)

    class _BusyOrig(Exception):
        sqlstate = "55P03"

    def _raise_busy(_session, _statement) -> bool:
        raise OperationalError(
            "UPDATE agent_nodes", {}, _BusyOrig("lock not available")
        )

    monkeypatch.setattr(
        "vonk_control.lifecycle_preflight.conditional_update", _raise_busy
    )
    with pytest.raises(UnknownOutcomeError) as exc:
        service.ensure(
            document=document,
            nodes={node_id: False},
            phase_index=0,
            request_key=str(uuid4()),
            actor="test",
            previous=None,
        )

    assert exc.value.typed_reason == WaitReason.SCOPE_CHANGED


def test_claim_contention_errors_classify_as_wait_not_500() -> None:
    """StaleDataError and OperationalError(55P03) classify as WAIT (HTTP 503 via middleware)."""

    class _BusyOrig(Exception):
        sqlstate = "55P03"

    assert disposition(StaleDataError("concurrent update")) is Disposition.WAIT
    assert (
        disposition(OperationalError("UPDATE", {}, _BusyOrig("lock not available")))
        is Disposition.WAIT
    )

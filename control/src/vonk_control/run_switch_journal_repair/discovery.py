"""Run switch journal repair: discovery."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, CursorResult, exists, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from vonk_agent_protocol.reason_codes.runs import JournalRepairCode
from vonk_control.admission_locking import AdmissionLockBusy, is_admission_contention
from vonk_control.lifecycle.evidence import Residue
from vonk_control.models.fleet import AgentNode, FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_operations.planning_helpers import _run_switch_payload
from vonk_control.strict_json import serialize_json_value

REPAIR_WAIT = JournalRepairCode.EVIDENCE_UNAVAILABLE


def journal_document(value: object) -> str:
    """Stable exact encoding of the SQL JSON document, including stored nulls."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _candidate(job: Job) -> RunSwitchOperationResult | None:
    raw = job.result
    if not isinstance(raw, dict):
        return None
    completed = raw.get("completed_bytes")
    total = raw.get("total_bytes")
    if (
        type(completed) is not int
        or completed <= 0
        or type(total) is not int
        or total != 0
        or raw.get("total_bytes_known") is not True
    ):
        return None
    corrected = dict(raw)
    corrected["completed_bytes"] = 0
    try:
        return RunSwitchOperationResult.model_validate_json(
            journal_document(corrected), strict=True
        )
    except TypeError, ValueError:
        return None


def is_zero_transfer_journal_fault(job: Job) -> bool:
    return _candidate(job) is not None


@dataclass(frozen=True, slots=True)
class _Discovery:
    """Transient complete lock declaration; never a persisted authority."""

    targets: tuple[str, ...]
    job_ids: tuple[str, ...]
    application_id: str | None
    native_ids: tuple[str, ...]
    attempt_ids: tuple[str, ...]
    fingerprints: tuple[tuple[str, str, str], ...]
    node_states: tuple[tuple[str, str, bool, int], ...]


def _fingerprint(
    row: AgentNode
    | Job
    | FleetProfileApplication
    | AgentOperation
    | AgentOperationAttempt,
) -> tuple[str, str, str]:
    # SQL ownership snapshots include state, cancellation, fences and samples.
    # Datetimes are encoded only for equality, never interpreted as a schedule.
    values = {
        column.key: (
            value.isoformat()
            if isinstance(value := getattr(row, column.key), datetime)
            else asdict(value)
            if isinstance(value, Residue)
            else serialize_json_value(value)
        )
        for column in row.__mapper__.columns
    }
    identity = str(row.node_id if isinstance(row, AgentNode) else row.id)
    return (
        row.__tablename__,
        identity,
        hashlib.sha256(journal_document(values).encode()).hexdigest(),
    )


def _discover(session: Session, operation_id: str) -> _Discovery | None:
    job = session.get(Job, operation_id, populate_existing=True)
    progress = _candidate(job) if job is not None else None
    if job is None or progress is None or progress.child_operation_id is None:
        return None
    child = session.get(Job, progress.child_operation_id, populate_existing=True)
    if child is None:
        return None
    nodes = tuple(
        session.scalars(
            select(AgentNode)
            .where(AgentNode.node_id.in_(job.targets))
            .execution_options(populate_existing=True)
        )
    )
    application = (
        session.get(
            FleetProfileApplication,
            progress.profile_application_id,
            populate_existing=True,
        )
        if progress.profile_application_id
        else None
    )
    operations = tuple(
        session.scalars(
            select(AgentOperation)
            .where(AgentOperation.parent_job_id == child.id)
            .execution_options(populate_existing=True)
        )
    )
    attempts = tuple(
        session.scalars(
            select(AgentOperationAttempt)
            .join(
                AgentOperation, AgentOperation.id == AgentOperationAttempt.operation_id
            )
            .where(
                AgentOperation.parent_job_id == child.id,
                AgentOperationAttempt.attempt == AgentOperation.current_attempt,
            )
            .execution_options(populate_existing=True)
        )
    )
    rows: list[
        AgentNode
        | Job
        | FleetProfileApplication
        | AgentOperation
        | AgentOperationAttempt
    ] = [job, child, *nodes, *operations, *attempts]
    if application is not None:
        rows.append(application)
    return _Discovery(
        targets=tuple(sorted(job.targets)),
        job_ids=tuple(sorted({job.id, child.id})),
        application_id=progress.profile_application_id,
        native_ids=tuple(sorted(row.id for row in operations)),
        attempt_ids=tuple(sorted(row.id for row in attempts)),
        fingerprints=tuple(sorted(_fingerprint(row) for row in rows)),
        node_states=tuple(
            sorted(
                (
                    node.node_id,
                    node.state,
                    node.revoked_at is not None,
                    node.workload_intent_ordinal,
                )
                for node in nodes
            )
        ),
    )


def _busy(error: OperationalError, what: str) -> AdmissionLockBusy:
    sqlstate = getattr(error.orig, "sqlstate", None) or getattr(
        error.orig, "pgcode", None
    )
    return AdmissionLockBusy(
        f"journal repair {what} is busy",
        sqlstate=sqlstate if isinstance(sqlstate, str) else None,
    )


def _lock_discovery_jobs(session: Session, job_ids: tuple[str, ...]) -> None:
    """Refresh discovery Jobs without a row lock; their versioned writes fence them."""
    for job_id in sorted(job_ids):
        session.get(Job, job_id, populate_existing=True)


def _busy_scope(error: OperationalError, what: str) -> AdmissionLockBusy:
    if is_admission_contention(error):
        return _busy(error, what)
    raise error


def _lock_child_native_scope(session: Session, child_id: str | None) -> None:
    if child_id is None:
        return
    try:
        operations = tuple(
            session.scalars(
                select(AgentOperation)
                .where(AgentOperation.parent_job_id == child_id)
                .order_by(AgentOperation.id)
                .with_for_update(of=AgentOperation, nowait=True)
                .execution_options(populate_existing=True)
            )
        )
    except OperationalError as error:
        raise _busy_scope(error, "order") from error
    if not operations:
        return
    try:
        session.scalars(
            select(AgentOperationAttempt)
            .where(
                AgentOperationAttempt.operation_id.in_(
                    tuple(operation.id for operation in operations)
                )
            )
            .order_by(AgentOperationAttempt.id)
            .with_for_update(of=AgentOperationAttempt, nowait=True)
            .execution_options(populate_existing=True)
        ).all()
    except OperationalError as error:
        raise _busy_scope(error, "attempt") from error


def _conditional_job_update(
    session: Session,
    job: Job,
    values: dict[str, object],
    *,
    node_states: tuple[tuple[str, str, bool, int], ...] = (),
) -> bool:
    """Advance one Job only when version, state, attempt, request and nodes match."""

    conditions: list[ColumnElement[bool]] = [
        Job.id == job.id,
        Job.kind == job.kind,
        Job.version == job.version,
        Job.state == job.state,
        Job.current_attempt == job.current_attempt,
        Job.request_id == job.request_id,
    ]
    for node_id, state, revoked, ordinal in node_states:
        conditions.append(
            exists(
                select(1).where(
                    AgentNode.node_id == node_id,
                    AgentNode.state == state,
                    AgentNode.revoked_at.is_not(None)
                    if revoked
                    else AgentNode.revoked_at.is_(None),
                    AgentNode.workload_intent_ordinal == ordinal,
                )
            )
        )
    is_pg = session.get_bind().dialect.name == "postgresql"
    if is_pg:
        session.execute(text("SET LOCAL lock_timeout = '1ms'"))
    try:
        result = session.execute(
            update(Job)
            .where(*conditions)
            .values(**values, version=job.version + 1)
            .execution_options(synchronize_session=False)
        )
    except OperationalError as error:
        if is_admission_contention(error):
            raise _busy(error, "operation") from error
        raise
    if is_pg:
        session.execute(text("RESET lock_timeout"))
    return isinstance(result, CursorResult) and result.rowcount == 1


def _plan_digest(job: Job) -> str:

    parent = _run_switch_payload(job)
    if parent is None:
        raise ValueError("accepted parent disappeared")
    return parent.plan_digest

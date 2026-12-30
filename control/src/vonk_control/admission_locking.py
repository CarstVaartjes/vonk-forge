"""Shared contention budgets, conflict classification, and transaction labeling.

Resource admission coordinates overlapping Sparks through per-node
``node_capacity`` compare-and-swap (see :mod:`vonk_control.node_capacity`).
The former 16-table ``_ROW_LOCK_ORDER`` and PostgreSQL advisory keys were
removed under owner-approved lock plan L11.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from sqlalchemy import Index, PrimaryKeyConstraint, UniqueConstraint, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason, WaitReason
from vonk_agent_protocol.outcome import InvalidRequestError, UnknownOutcomeError
from vonk_agent_protocol.reason_codes.admission import AdmissionCode
from vonk_control import (
    models as _models,  # noqa: F401 -- loads every mapped table onto Base.metadata
)
from vonk_control.bounded_retry import REQUEST_PAUSES, bounded_attempts
from vonk_control.model_primitives import Base
from vonk_control.settings import DATABASE_WAIT_BUDGETS

_BUSY_SQLSTATES = frozenset({"55P03", "40P01", "40001", "57014"})


class AdmissionLockBusy(UnknownOutcomeError, RuntimeError):
    """An admission could not commit within its contention or CAS bound.

    Raised when a target node's ``node_capacity`` version changed concurrently
    (requiring a fresh re-plan) or when PostgreSQL aborted a bounded lock wait.
    ``holder`` names the kind of work involved when known; ``sqlstate`` carries
    the PostgreSQL condition when a database error ended the attempt.
    """

    #: A live owner or dependency holds the work: a wait, never a spent retry.
    disposition = Disposition.WAIT

    code = AdmissionCode.CAPACITY_BUSY

    def __init__(
        self,
        message: str,
        *,
        holder: str | None = None,
        sqlstate: str | None = None,
    ) -> None:
        super().__init__(message)
        self.holder = holder
        self.sqlstate = sqlstate


#: An admission that has been refused this many times in a row stops trying and
#: starts queueing (bounded by ``patient_admission_lock_timeout_ms``).
PATIENT_AFTER_RETRIES = 3


def admission_attempts() -> Iterator[int]:
    """The attempts of one request-led admission (see ``bounded_retry``).

    A CAS mismatch or contention refusal normally clears in milliseconds, so
    a request that queues work retries it ``PATIENT_AFTER_RETRIES`` times in all
    before it reports the refusal to its requester.
    """

    return bounded_attempts(REQUEST_PAUSES[: PATIENT_AFTER_RETRIES - 1])


_PATIENCE_MS: ContextVar[int] = ContextVar("vonk_admission_patience_ms", default=0)


@contextmanager
def patient_admission(refused_retries: int) -> Generator[None]:
    """Widen admission lock waits to ``patient_admission_lock_timeout_ms``.

    After ``PATIENT_AFTER_RETRIES`` refusals the owning operation asks for
    patience so bounded implicit foreign-key/index/row waits get a wider finite
    budget before giving up.
    """

    if refused_retries < PATIENT_AFTER_RETRIES:
        yield
        return
    token = _PATIENCE_MS.set(DATABASE_WAIT_BUDGETS.patient_admission_lock_timeout_ms)
    try:
        yield
    finally:
        _PATIENCE_MS.reset(token)


def _patient() -> bool:
    return _PATIENCE_MS.get() > 0


def busy_detail(error: BaseException | None) -> str:
    """One sentence saying why an admission was refused and who held the way.

    Walks the exception chain for the lock failure (or the database error that
    carries a SQLSTATE).  A refusal that is not lock contention (a stale
    inventory, a mapping not yet ready, a port in use) names its own cause
    instead of being reported as a busy capacity writer.
    """

    seen: set[int] = set()
    cursor = error
    while cursor is not None and id(cursor) not in seen:
        seen.add(id(cursor))
        if isinstance(cursor, AdmissionLockBusy):
            return f"Admission is waiting for the Controller capacity writer: {cursor}"
        if isinstance(cursor, DBAPIError):
            return (
                "Admission is waiting for the Controller capacity writer: "
                f"database refused the lock (SQLSTATE {_sqlstate(cursor)})"
            )
        cursor = cursor.__cause__ or cursor.__context__
    return (
        f"Admission is waiting: {error}"
        if error is not None
        else "Admission is waiting"
    )


def is_admission_contention(error: DBAPIError) -> bool:
    """Whether PostgreSQL aborted an admission transaction for bounded wait."""

    original = error.orig
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return sqlstate in _BUSY_SQLSTATES


class Conflict(StrEnum):
    """What a unique-constraint violation on an admission path means.

    A conflict re-plans, never loops: the same plan is never written twice.
    """

    #: An assumption of the plan was taken by another writer (a port, a slot,
    #: a number): decide again with the conflict as input.
    REPLAN = "replan"
    #: The request's own identity already has a record: that record answers.
    REPLAY = "replay"
    #: Anything else is a defect: fail at once, naming the constraint.
    DEFECT = "defect"


#: Every constraint whose violation an admission path decides, by the name
#: PostgreSQL reports.  Unnamed constraints carry PostgreSQL's default names
#: (``<table>_<columns>_key``, ``<table>_pkey``).  A name not listed is a DEFECT.
CONSTRAINTS: Mapping[str, Conflict] = MappingProxyType(
    {
        # Plan assumptions.
        "uq_promised_node_port": Conflict.REPLAN,
        "uq_active_node_port": Conflict.REPLAN,
        "recipe_library_sync_runs_active_slot_key": Conflict.REPLAN,
        "uq_fleet_profiles_number": Conflict.REPLAN,
        "gateway_external_deployments_alias_key": Conflict.REPLAN,
        "agent_certificate_rotations_pkey": Conflict.REPLAN,
        # Request identities.
        "jobs_request_id_key": Conflict.REPLAY,
        "artifact_jobs_request_id_key": Conflict.REPLAY,
        "model_cache_operations_request_key_key": Conflict.REPLAY,
        "recipe_library_sync_runs_request_key_key": Conflict.REPLAY,
        "local_certificate_issuance_pkey": Conflict.REPLAY,
        "fleet_profile_applications_request_key_key": Conflict.REPLAY,
        "uq_distribution_plan_node": Conflict.REPLAY,
        # A reclaim racing a reclaim inserts the same successor id: the second
        # pass finds it active (same content) or refuses ASSIGNMENT_CONFLICT.
        "artifact_distribution_assignments_pkey": Conflict.REPLAY,
        "route_publication_owner_pkey": Conflict.REPLAY,
        "recipe_source_bundles_pkey": Conflict.REPLAY,
        "fleet_profiles_name_key": Conflict.REPLAY,
        "uq_catalog_document_identity": Conflict.REPLAY,
        "cluster_mappings_placement_digest_key": Conflict.REPLAY,
    }
)

_UNIQUE_VIOLATIONS = frozenset(
    {"23505", "SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY"}
)
_SQLITE_UNIQUE = re.compile(r"UNIQUE constraint failed: (.+)")
_SQLITE_CHECK = re.compile(r"CHECK constraint failed: (\S+)")
_SAFE_NAME = re.compile(r"[A-Za-z0-9_]{1,128}")
_SAFE_SQLSTATE = re.compile(r"[0-9A-Z_]{5,40}")
_UNKNOWN_CONSTRAINT = "unknown-constraint"


class ConstraintReplan(UnknownOutcomeError):
    """A plan assumption was taken by another writer: plan again with it."""

    code = WaitReason.SCOPE_CHANGED.value

    def __init__(
        self,
        message: str | None = None,
        *,
        constraint: str,
        sqlstate: str | None = None,
    ) -> None:
        super().__init__(
            message
            or f"Database constraint {constraint} was taken by another writer; "
            "the request is planned again.",
            reason=WaitReason.SCOPE_CHANGED,
        )
        self.constraint = constraint
        self.sqlstate = sqlstate


class ConstraintDefect(InvalidRequestError):
    """An unregistered constraint refused the write: fail at once, with evidence."""

    def __init__(self, constraint: str, sqlstate: str | None) -> None:
        super().__init__(
            f"Database constraint {constraint} refused the write "
            f"(SQLSTATE {sqlstate or 'not reported'}); the request is not retried.",
            reason=InvalidRequestReason.CONFLICT,
        )
        self.constraint = constraint
        self.sqlstate = sqlstate


class ConstraintReplay(InvalidRequestError):
    """The request's identity already has a record; ``replay`` returns it."""

    def __init__(self, constraint: str, sqlstate: str | None) -> None:
        super().__init__(
            f"Database constraint {constraint} already holds this request.",
            reason=InvalidRequestReason.DUPLICATE,
        )
        self.constraint = constraint
        self.sqlstate = sqlstate

    def replay[R](self, lookup: Callable[[], R | None]) -> R:
        """The record that answers the request, or a DEFECT when there is none."""

        found = lookup()
        if found is None:
            raise ConstraintDefect(self.constraint, self.sqlstate) from None
        return found


def constraint_conflict(error: IntegrityError) -> tuple[Conflict, str]:
    """Decide a violation by its constraint name; an unknown name is a DEFECT."""

    conflict, constraint, _ = _decided(error)
    return conflict, constraint


@contextmanager
def admitting() -> Generator[None]:
    """Turn a constraint violation inside this block into its typed conflict.

    Enter it outside the transaction (``with admitting(), sessions.begin()``)
    so a violation met at commit is decided too.  REPLAN raises
    ``ConstraintReplan``, REPLAY ``ConstraintReplay`` (whose ``replay`` returns
    the existing record) and DEFECT ``ConstraintDefect``.  The evidence is the
    constraint name and SQLSTATE, never SQL text or parameters.
    """

    try:
        yield
    except IntegrityError as error:
        conflict, constraint, sqlstate = _decided(error)
        if conflict is Conflict.REPLAN:
            raise ConstraintReplan(constraint=constraint, sqlstate=sqlstate) from None
        if conflict is Conflict.REPLAY:
            raise ConstraintReplay(constraint, sqlstate) from None
        raise ConstraintDefect(constraint, sqlstate) from None


def _decided(error: IntegrityError) -> tuple[Conflict, str, str | None]:
    """The decision, with its evidence: constraint name and SQLSTATE.

    Only a unique-key violation can be a REPLAN or a REPLAY; a check, foreign
    key or not-null violation is a DEFECT whatever its name.
    """

    original = error.orig
    sqlstate = (
        getattr(original, "sqlstate", None)
        or getattr(original, "pgcode", None)
        or getattr(original, "sqlite_errorname", None)
    )
    diagnostic = getattr(original, "diag", None)
    name = getattr(diagnostic, "constraint_name", None)
    sqlite = _SQLITE_UNIQUE.match(str(original))
    if name is None and sqlite is not None:
        name = _sqlite_constraint(sqlite.group(1))
    check = _SQLITE_CHECK.match(str(original))
    if name is None and check is not None:
        name = check.group(1)
    constraint = (
        name
        if isinstance(name, str) and _SAFE_NAME.fullmatch(name)
        else _UNKNOWN_CONSTRAINT
    )
    unique = sqlstate in _UNIQUE_VIOLATIONS or sqlite is not None
    return (
        CONSTRAINTS.get(constraint, Conflict.DEFECT) if unique else Conflict.DEFECT,
        constraint,
        sqlstate
        if isinstance(sqlstate, str) and _SAFE_SQLSTATE.fullmatch(sqlstate)
        else None,
    )


def _sqlite_constraint(reported: str) -> str | None:
    """PostgreSQL's name for the unique key SQLite reports by its columns."""

    qualified = [part.strip() for part in reported.split(",")]
    tables = {part.partition(".")[0] for part in qualified}
    if len(tables) != 1:
        return None
    (table_name,) = tables
    columns = tuple(part.partition(".")[2] for part in qualified)
    table = Base.metadata.tables.get(table_name)
    if table is None:
        return None
    names = sorted(
        _default_name(table_name, key)
        for key in (*table.constraints, *table.indexes)
        if isinstance(key, PrimaryKeyConstraint | UniqueConstraint)
        or (isinstance(key, Index) and key.unique)
        if tuple(column.name for column in key.columns) == columns
    )
    if not names:
        return None
    # Partial indexes over the same columns: decided alike, or not at all.
    if len({CONSTRAINTS.get(name, Conflict.DEFECT) for name in names}) != 1:
        return None
    return names[0]


def _default_name(
    table: str, key: PrimaryKeyConstraint | UniqueConstraint | Index
) -> str:
    if isinstance(key.name, str):
        return key.name
    if isinstance(key, PrimaryKeyConstraint):
        return f"{table}_pkey"
    return "_".join((table, *(column.name for column in key.columns), "key"))


def admission_wait_exhausted(error: BaseException) -> bool:
    """Whether this request already spent a PostgreSQL wait budget.

    Implicit index/FK lock timeouts and statement timeouts have already waited;
    repeating them in the request multiplies the admission latency. CAS version
    mismatches and immediate refusals are normalized as AdmissionLockBusy and
    can still retry. Patient admission waits have their own explicit finite
    budget.
    """

    seen: set[int] = set()
    cursor: BaseException | None = error
    while cursor is not None and id(cursor) not in seen:
        seen.add(id(cursor))
        if isinstance(cursor, AdmissionLockBusy):
            return cursor.sqlstate == "57014" or (
                _patient() and cursor.sqlstate == "55P03"
            )
        if isinstance(cursor, DBAPIError):
            return _sqlstate(cursor) in {"55P03", "57014"}
        cursor = cursor.__cause__ or cursor.__context__
    return False


_HOLDER_PREFIX = "vonk:"


def label_transaction(session: Session, holder: str) -> None:
    """Name this transaction's work in ``pg_stat_activity`` until it ends."""

    if session.get_bind().dialect.name != "postgresql":
        return
    with session.no_autoflush:
        session.execute(
            text("SELECT set_config('application_name', :name, true)"),
            {"name": f"{_HOLDER_PREFIX}{holder}"[:63]},
        )


def set_admission_timeout(session: Session) -> None:
    """Apply the fixed admission bound to implicit index/FK/CAS waits."""

    if session.get_bind().dialect.name != "postgresql":
        return
    timeout = _PATIENCE_MS.get() or DATABASE_WAIT_BUDGETS.admission_lock_timeout_ms
    with session.no_autoflush:
        session.execute(
            text("SELECT set_config('lock_timeout', :timeout, true)"),
            {"timeout": f"{timeout}ms"},
        )


def _sqlstate(error: DBAPIError) -> str | None:
    original = error.orig
    return getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)


@dataclass(frozen=True, slots=True)
class AdmissionLockHolder:
    """Legacy wire shape kept empty now that admission uses ``node_capacity`` CAS."""

    node_id: str | None
    namespace: str
    holder: str
    state: str
    transaction_age_seconds: float
    query: str


@dataclass(frozen=True, slots=True)
class OpenTransaction:
    """One open database transaction observed in ``pg_stat_activity``."""

    application_name: str
    state: str
    transaction_age_seconds: float
    query: str


@dataclass(frozen=True, slots=True)
class AdmissionLockReport:
    held: tuple[AdmissionLockHolder, ...]
    open_transactions: tuple[OpenTransaction, ...]


def report_admission_locks(session: Session) -> AdmissionLockReport:
    """Read only: open database transactions.

    Admission no longer holds advisory keys (replaced by ``node_capacity`` CAS
    under lock plan L11), so ``held`` is always empty while
    ``open_transactions`` continues to surface active client backends.
    """

    if session.get_bind().dialect.name != "postgresql":
        return AdmissionLockReport((), ())
    open_rows = session.execute(
        text(
            "SELECT application_name, state, "
            "EXTRACT(EPOCH FROM (now() - xact_start)), "
            "left(regexp_replace(query, '\\s+', ' ', 'g'), 80) "
            "FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND xact_start IS NOT NULL "
            "AND backend_type = 'client backend' ORDER BY xact_start LIMIT 50"
        )
    ).all()
    return AdmissionLockReport(
        (),
        tuple(
            OpenTransaction(
                (name or "unnamed").removeprefix(_HOLDER_PREFIX),
                state,
                float(age or 0),
                query,
            )
            for name, state, age, query in open_rows
        ),
    )

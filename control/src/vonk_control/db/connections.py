"""Db: connections."""

import sys
import time
from collections.abc import Callable
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import (
    DBAPIError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
)
from sqlalchemy.exc import (
    TimeoutError as SQLAlchemyTimeoutError,
)
from sqlalchemy.orm import Session, sessionmaker

from vonk_control import (
    models as _models,  # noqa: F401 -- loads every mapped table onto Base.metadata
)
from vonk_control.db.constants import (
    _ALEMBIC_CONFIG,
    _DATABASE_RETRYABLE_ERRORS,
    _DATABASE_STARTUP_TIMEOUT_SECONDS,
)
from vonk_control.exact_integer_adoption import reconcile_exact_integer_schema
from vonk_control.fleet_events.outbox import FleetEventRecorder
from vonk_control.logging import redact_text
from vonk_control.model_primitives import Base
from vonk_control.settings import DATABASE_WAIT_BUDGETS
from vonk_control.stored.rows import install_write_guard


class _DatabaseStartupContention(RuntimeError):
    """The current schema owner remains busy; retry after releasing ownership."""


def _database_sqlstate(error: BaseException) -> str | None:
    if not isinstance(error, DBAPIError):
        return None
    code = getattr(error.orig, "sqlstate", None)
    return code if isinstance(code, str) else None


# Lock timeout and deadlock victim: the transaction rolled back, nothing is wrong
# with the schema, and the same attempt can succeed on the next try.
_CONTENTION_SQLSTATES = frozenset({"55P03", "40P01"})


def _reraise_contention(error: SQLAlchemyError) -> None:
    """Let contention propagate so startup retries; every other error is the caller's."""
    if _database_sqlstate(error) in _CONTENTION_SQLSTATES:
        raise error


def _driver_detail(error: BaseException) -> str:
    """The driver's own words for a failure, redacted and one line long.

    libpq and psycopg state the cause (resolution, refusal, timeout, closed
    connection, authentication) in the message; no structured code exists.
    """
    driver = getattr(error, "orig", None) or error
    message = " ".join(str(driver).split())
    return redact_text(message or type(driver).__name__)[:400]


def _startup_retryable(error: BaseException) -> bool:
    if isinstance(error, (_DatabaseStartupContention, SQLAlchemyTimeoutError)):
        return True
    if not isinstance(error, (InterfaceError, OperationalError)):
        return False
    code = _database_sqlstate(error)
    # Failed connection establishment carries no SQLSTATE, even after a server
    # authentication refusal, so it stays retryable; the log names the driver's
    # message. Retry is bounded and never changes credentials or grants access.
    # Retry only a connection fault or PostgreSQL's cannot-connect-now startup
    # response. Permissions, schema damage and integrity refusals remain fatal.
    return code is None or code.startswith("08") or code == "57P03"


def postgresql_connect_args(*, component: str) -> dict[str, int | str]:
    """The shared connection and server budgets for every PostgreSQL engine."""
    budgets = DATABASE_WAIT_BUDGETS
    return {
        "connect_timeout": budgets.connect_timeout_seconds,
        "options": " ".join(
            (
                f"-c application_name=vonk:{component}",
                f"-c lock_timeout={budgets.lock_timeout_ms}",
                f"-c statement_timeout={budgets.statement_timeout_ms}",
                f"-c transaction_timeout={budgets.transaction_timeout_ms}",
                "-c idle_in_transaction_session_timeout="
                + f"{budgets.idle_in_transaction_timeout_ms}",
                # Controller commits do not wait for the WAL fsync that model
                # downloads on the shared pool stall; revocations opt back in
                # with require_durable_commit.
                "-c synchronous_commit=off",
            )
        ),
    }


def require_durable_commit(session: Session) -> None:
    """Make this transaction's commit wait for the WAL flush (PostgreSQL only).

    Controller connections commit asynchronously; call this inside the
    transaction of every write whose success is acknowledged as a security
    state change (revocation, certificate state), so a crash cannot undo it.
    """
    if session.get_bind().dialect.name != "sqlite":
        session.execute(text("SELECT set_config('synchronous_commit', 'on', true)"))


def build_engine(database_url: str, *, component: str = "control") -> Engine:
    """Build the one engine every component shares.

    The fixed wait budgets bound every wait; PostgreSQL receives all four
    server-side timeouts per connection, and its pool is explicitly bounded so
    a saturated pool fails within the pool timeout instead of queueing a
    connection forever. SQLite accepts neither the server options nor an
    explicit pool size, so it keeps the default pool.

    ``component`` becomes the connections' ``application_name`` (``vonk:<name>``),
    so ``pg_stat_activity`` names the Controller process behind any session; an
    admission transaction narrows it to the kind of work it is doing.
    """

    budgets = DATABASE_WAIT_BUDGETS
    # Every JSON column write is checked against its contract (stored_columns);
    # the guard defaults to strict so invalid writes fail at the writer.

    install_write_guard()
    if "postgres" in database_url:
        # transaction_timeout exists only on PostgreSQL 17+; the deployed
        # Compose service pins postgres:18.6@sha256:edb0c08dc33befd0262ab3b5cf1c4f3f8cfd8b09e88c05b45adee29d6761ddb6, so the server accepts it.
        return create_engine(
            database_url,
            pool_pre_ping=True,
            pool_size=budgets.pool_size,
            max_overflow=budgets.max_overflow,
            pool_timeout=budgets.pool_timeout_seconds,
            connect_args=postgresql_connect_args(component=component),
        )
    engine = create_engine(database_url, pool_pre_ping=True, connect_args={})
    if engine.dialect.name == "sqlite":
        # The engine has not escaped to a service or worker. Adopt historical
        # owning projections on one exclusive checkout before any mapped read.

        try:
            reconcile_exact_integer_schema(engine)
        except BaseException:
            engine.dispose()
            raise
    return engine


def session_factory(engine: Engine) -> sessionmaker[Session]:

    sessions = sessionmaker(engine, expire_on_commit=False)
    FleetEventRecorder.install(sessions)
    return sessions


def run_with_database_startup_retry[T](
    operation: Callable[[], T],
    *,
    timeout_seconds: float = _DATABASE_STARTUP_TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    label: str = "database",
) -> T:
    """Connection failures and startup-owner contention share one deadline.

    Container DNS and PostgreSQL can become available in either order after a
    host or Docker restart.  Keep startup deterministic by retrying only
    typed connection faults, connection establishment failures and exact startup
    contention. Diagnostics carry the driver's own redacted message and the
    fixed deadline never resets. Known schema and permission refusals remain
    fatal immediately; a handshake failure without SQLSTATE stays retryable
    until the bounded attempt expires.
    The deadline controls retry admission; an individual connection attempt has
    its own per-host driver budget and can finish after that deadline.
    """
    if timeout_seconds < 0 or timeout_seconds > 900:
        raise ValueError("database startup timeout is outside the safe bound")
    deadline = monotonic() + timeout_seconds
    delay = 0.5
    attempts = 0
    while True:
        try:
            return operation()
        except (*_DATABASE_RETRYABLE_ERRORS, _DatabaseStartupContention) as error:
            if not _startup_retryable(error):
                if isinstance(error, (InterfaceError, OperationalError)):
                    print(
                        f"{label} startup failed; not retrying; "
                        f"{_driver_detail(error)}",
                        file=sys.stderr,
                        flush=True,
                    )
                raise
            remaining = deadline - monotonic()
            if remaining <= 0:
                if (
                    isinstance(error, (InterfaceError, OperationalError))
                    and _database_sqlstate(error) is None
                ):
                    print(
                        f"{label} startup deadline expired; "
                        f"{_driver_detail(error)}; credentials unchanged",
                        file=sys.stderr,
                        flush=True,
                    )
                raise
            wait = min(delay, remaining)
            attempts += 1
            if isinstance(error, _DatabaseStartupContention):
                failure = str(error)
            elif isinstance(error, (InterfaceError, OperationalError)):
                code = _database_sqlstate(error)
                failure = (
                    f"{type(error).__name__}; SQLSTATE {code}; {_driver_detail(error)}"
                    if code is not None
                    else _driver_detail(error)
                )
            else:
                failure = type(error).__name__
            print(
                f"{label} unavailable during startup (attempt {attempts}; "
                f"{failure}); retrying in {wait:.1f}s",
                file=sys.stderr,
                flush=True,
            )
            sleep(wait)
            delay = min(delay * 2, 10.0)


#: SQLSTATEs that mean the API has not finished this image's schema: a mapped
#: table or column is absent, or the upgrade holds the table (lock, deadlock).
_SCHEMA_OWNER_AT_WORK = frozenset({"42P01", "42703", "55P03", "40P01"})


def wait_for_database(
    database_url: str,
    *,
    timeout_seconds: float = _DATABASE_STARTUP_TIMEOUT_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Wait until PostgreSQL answers and carries every table and column mapped here.

    The API owns schema creation and reconciliation and starts beside the
    worker, not before it: while the owner is still at work startup waits
    within the same bounded deadline. Any other refusal stays fatal.
    """

    def connect_once() -> None:
        engine = build_engine(database_url)
        try:
            with engine.connect() as connection:
                # One statement per transaction: the probe never keeps a lock
                # while it waits for the next table, so it cannot deadlock the
                # API's schema upgrade.
                connection.execution_options(isolation_level="AUTOCOMMIT")
                for table in Base.metadata.sorted_tables:
                    connection.execute(select(*table.columns).limit(0))
        except DBAPIError as error:
            if _database_sqlstate(error) not in _SCHEMA_OWNER_AT_WORK:
                raise
            raise _DatabaseStartupContention(
                "Controller schema is not current yet "
                f"({_driver_detail(error)}); the API owns it"
            ) from None
        finally:
            engine.dispose()

    run_with_database_startup_retry(
        connect_once,
        timeout_seconds=timeout_seconds,
        sleep=sleep,
        label="PostgreSQL",
    )


def upgrade_schema(
    database_url: str,
    *,
    config_path: Path = _ALEMBIC_CONFIG,
    connection: Connection | None = None,
) -> None:
    """Apply the baseline revision, then let startup reconcile live metadata."""
    if not database_url.strip():
        raise RuntimeError("database URL secret is empty")
    config = Config(str(config_path))
    # ConfigParser treats percent signs as interpolation markers.
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    if connection is not None:
        config.attributes["connection"] = connection
    command.upgrade(config, "head")

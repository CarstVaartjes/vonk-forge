"""Validated atomic LiteLLM publication for database-authoritative recipe runs."""

from __future__ import annotations

import ipaddress
import logging
import re
import threading
import uuid
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic import TypeAdapter
from sqlalchemy import select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.identifiers import NodeId
from vonk_agent_protocol.lifecycle_vocabulary import (
    SecurityRefusalReason,
    WaitReason,
)
from vonk_agent_protocol.outcome import SecurityRefusalError, UnknownOutcomeError
from vonk_agent_protocol.route_activation import ActivationMarker
from vonk_control.admission_locking import ConstraintReplay, admitting
from vonk_control.bounded_retry import REQUEST_PAUSES, bounded_attempts
from vonk_control.failures.classification import disposition
from vonk_control.gateway.litellm import LiteLlmGeneration, LiteLlmPolicy, RouteState
from vonk_control.gateway.route_bundle_contract import RouteEndpointDocument
from vonk_control.models.jobs import Job
from vonk_control.models.routes import RoutePublication, RoutePublicationOwner
from vonk_control.stored.documents import RouteClaimMarker
from vonk_control.stored.states import RouteHold

_NODE_ID = TypeAdapter(NodeId)
_UPSTREAM_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,119}\Z")
# A serving route is kept while its Sparks keep talking to the Controller,
# even when their rank reports are missing; a Spark silent this long is gone.
_LOGGER = logging.getLogger(__name__)
_WITHDRAWAL_ATTEMPTS = 5
_WITHDRAWAL_BACKOFF_SECONDS = 0.05
#: A Stop's withdrawal is restored when no Stop follows within this grace
#: (longer than the acknowledgement wait).
STOP_DISPATCH_GRACE = timedelta(minutes=5)
#: What a person reads while the withdrawn route of a running run is held.
HOLD_NOTES = {
    RouteHold.STOP_PENDING: "route withdrawn for a Stop that is not dispatched yet",
    RouteHold.HEALTH_RECOVERY: "recipe rank health requires recovery",
}
_SQLITE_ROUTE_PUBLICATION_LOCK = threading.RLock()
# The one in-flight publication claim lives beside the active publication, in
# its own row, so an observer reading the active publication never sees a
# half-made generation.
RECIPE_ROUTE_CLAIM_ID = str(
    uuid.uuid5(uuid.NAMESPACE_URL, "https://vonkforge.ai/local-recipes/claim")
)


class RecipeRouteError(RuntimeError):
    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        super().__init__(message)
        self.run_id = run_id


class RecipeRankStopped(RecipeRouteError):
    """A durable rank reports a stopped or failed workload, requiring recovery."""


class RecipeEndpointAuthorityRefused(SecurityRefusalError, RecipeRouteError):
    """A route violates the enforced network or node-revocation boundary."""

    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        SecurityRefusalError.__init__(
            self, message, reason=SecurityRefusalReason.FORBIDDEN
        )
        self.run_id = run_id


class RecipeRouteNotReady(UnknownOutcomeError, RecipeRouteError):
    """Bounded observation of missing or unmatched publication evidence."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        UnknownOutcomeError.__init__(
            self, message, reason=WaitReason.OBSERVATION_UNAVAILABLE
        )
        self.run_id = run_id


class RecipeRouteOwnerBusy(RecipeRouteNotReady):
    """Another publisher holds the route publication owner: a wait, not a failure."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    #: A live owner or dependency holds the work: a wait, never a spent retry.
    disposition = Disposition.WAIT


class RecipeRouteSuperseded(RecipeRouteNotReady):
    """A newer route change replaced this publication before it completed.

    Nothing was recorded for the superseded publication; the next attempt
    reads the current state again, so this is never a failed attempt.
    """

    code = WaitReason.SCOPE_CHANGED.value

    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        UnknownOutcomeError.__init__(self, message, reason=WaitReason.SCOPE_CHANGED)
        self.run_id = run_id


class _RecipeRunContended(UnknownOutcomeError, RecipeRouteError):
    """A stale run decision yields to the next tick, unlike a settled deadline."""

    code = WaitReason.SCOPE_CHANGED.value

    disposition = Disposition.WAIT

    def __init__(self, message: str) -> None:
        UnknownOutcomeError.__init__(self, message, reason=WaitReason.SCOPE_CHANGED)
        self.run_id = None


class RecipeRecoveryDeadlineError(UnknownOutcomeError, RecipeRouteError):
    """The bounded recovery scope ended before publication was confirmed."""

    code = WaitReason.SCOPE_CHANGED.value

    def __init__(self, message: str, *, run_id: str | None = None) -> None:
        UnknownOutcomeError.__init__(self, message, reason=WaitReason.SCOPE_CHANGED)
        self.run_id = run_id


class _ActivatedRecipeRouteError(UnknownOutcomeError, RecipeRouteError):
    code = WaitReason.RUNTIME_EFFECT_UNCONFIRMED.value

    def __init__(self, message: str, *, generation: LiteLlmGeneration) -> None:
        UnknownOutcomeError.__init__(
            self, message, reason=WaitReason.RUNTIME_EFFECT_UNCONFIRMED
        )
        self.run_id = None
        self.generation = generation


def publication_disposition(error: BaseException) -> Disposition:
    """Preserve the shared verdict, including deterministic failures.

    A typed unknown publication is observed with bounded backoff. Invalid
    input and security refusals end immediately with their evidence.
    """
    return disposition(error)


@dataclass(frozen=True)
class _RecipeEndpoint:
    node_id: str
    address: str
    port: int
    observed_at: datetime
    operation_id: str

    @property
    def api_base(self) -> str:
        address = ipaddress.ip_address(self.address)
        host = (
            f"[{address}]"
            if isinstance(address, ipaddress.IPv6Address)
            else str(address)
        )
        return f"http://{host}:{self.port}/v1"

    def route_document(self) -> RouteEndpointDocument:
        return RouteEndpointDocument(
            address=self.address,
            node_id=self.node_id,
            observed_at=self.observed_at.isoformat(),
            operation_id=self.operation_id,
            path="/v1",
            port=self.port,
            scheme="http",
        )


@dataclass(frozen=True)
class _RecipeCandidate:
    state: RouteState
    included: frozenset[str]
    policy: LiteLlmPolicy
    endpoints: dict[str, _RecipeEndpoint]


@dataclass(frozen=True)
class _RecipeWithdrawal:
    candidate: _RecipeCandidate
    #: The runs left out, each with what refused it (``None``: the caller asked).
    excluded: Mapping[str, str | None]


@dataclass(frozen=True)
class _AtomicRecipeGeneration(LiteLlmGeneration):
    activation_marker: ActivationMarker


@dataclass(frozen=True)
class _RecoveryPublication:
    job: Job
    deadline: datetime


@dataclass(frozen=True)
class _Claim:
    """A publication claimed in a short transaction.

    ``ordinal`` counts claims; ``base_generation`` is the owner generation the
    claim was made against. A completion that finds either the claim replaced
    or the owner moved on is superseded and records nothing.
    """

    ordinal: int
    base_generation: int


@dataclass(frozen=True)
class _Publication:
    """One claimed publication: effect with no transaction open, then record."""

    claim: _Claim
    effect: Callable[[], LiteLlmGeneration]
    complete: Callable[[Session, LiteLlmGeneration], None]
    fail: Callable[[Session, Exception], None] | None = None
    # A recovering run's failure is committed on the run; it must not stop the
    # maintenance pass that found it from being reported as progress.
    contained: bool = False


def route_publication_owner_cas_statement(expected_generation: int):
    """Fence one publication transaction on the owner row's generation.

    The conditional UPDATE is the compare-and-swap: zero matched rows means a
    concurrent publisher changed the owner generation after this transaction
    read it.
    """

    return (
        update(RoutePublicationOwner)
        .where(
            RoutePublicationOwner.singleton_id == 1,
            RoutePublicationOwner.owner_generation == expected_generation,
        )
        .values(owner_generation=RoutePublicationOwner.owner_generation)
        .execution_options(synchronize_session=False)
    )


def _select_publication_owner(
    session: Session, *, refresh: bool = False
) -> RoutePublicationOwner | None:
    statement = select(RoutePublicationOwner).where(
        RoutePublicationOwner.singleton_id == 1
    )
    if refresh:
        statement = statement.execution_options(populate_existing=True)
    return session.scalar(statement)


def lock_route_publication_owner_in_session(
    session: Session,
) -> RoutePublicationOwner:
    """Ensure and CAS-claim the singleton owner inside the caller's transaction.

    A busy owner (55P03) propagates as an OperationalError to the caller's
    bounded contention handler; a lost CAS raises RecipeRouteOwnerBusy.
    """

    owner = _select_publication_owner(session)
    if owner is None:
        try:
            with admitting(), session.begin_nested():
                session.add(
                    RoutePublicationOwner(
                        singleton_id=1,
                        owner_generation=0,
                    )
                )
                session.flush()
        except ConstraintReplay:
            pass  # another publisher created it first: claim theirs below
        owner = _select_publication_owner(session, refresh=True)
    if owner is None:
        raise RecipeRouteNotReady("route publication owner is unavailable")
    expected_generation = owner.owner_generation
    previous_timeout: str | None = None
    postgres = session.get_bind().dialect.name == "postgresql"
    if postgres:
        captured = session.scalar(text("SHOW lock_timeout"))
        previous_timeout = captured if isinstance(captured, str) else None
        session.execute(text("SELECT set_config('lock_timeout', '1ms', true)"))
    guarded = session.execute(
        route_publication_owner_cas_statement(expected_generation)
    )
    if getattr(guarded, "rowcount", 0) != 1:
        raise RecipeRouteOwnerBusy("route publication owner changed; re-read")
    if previous_timeout is not None:
        session.execute(
            text("SELECT set_config('lock_timeout', :timeout, true)"),
            {"timeout": previous_timeout},
        )
    owner = _select_publication_owner(session, refresh=True)
    if owner is None:
        raise RecipeRouteNotReady("route publication owner is unavailable")
    return owner


@contextmanager
def route_publication_transaction(
    sessions: sessionmaker[Session],
    pauses: Sequence[float] = REQUEST_PAUSES,
) -> Generator[Session]:
    """Reobserve acquisition in fresh transactions; never retry the caller's body.

    ``pauses=()`` tries once, for a caller that paces a held owner itself.
    """
    last: RecipeRouteNotReady | None = None
    for _attempt in bounded_attempts(pauses):
        stack = ExitStack()
        session = stack.enter_context(sessions())
        try:
            if session.get_bind().dialect.name == "sqlite":
                if not _SQLITE_ROUTE_PUBLICATION_LOCK.acquire(blocking=False):
                    raise RecipeRouteOwnerBusy("route publication owner is busy")
                stack.callback(_SQLITE_ROUTE_PUBLICATION_LOCK.release)
            stack.enter_context(session.begin())
            lock_route_publication_owner_in_session(session)
            break
        except RecipeRouteNotReady as error:
            last = error
            session.rollback()
            stack.close()
        except SQLAlchemyError as error:
            cause = getattr(error, "orig", None)
            sqlstate = getattr(cause, "sqlstate", None) or getattr(
                cause, "pgcode", None
            )
            if sqlstate == "55P03":
                last = RecipeRouteOwnerBusy(
                    "route publication owner is busy (lock not available, 55P03)"
                )
            else:
                last = RecipeRouteNotReady("route publication owner is unavailable")
            last.__cause__ = error
            session.rollback()
            stack.close()
    else:
        assert last is not None
        raise last
    with stack:
        yield session


def _claim_ordinal(claim_row: RoutePublication | None) -> int | None:
    marker = None if claim_row is None else claim_row.activation_marker
    if isinstance(marker, RouteClaimMarker):
        return marker.claim_ordinal
    value = marker.get("claim_ordinal") if isinstance(marker, Mapping) else None
    return value if type(value) is int else None


def _aware(value: datetime) -> datetime:
    return (
        value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    ).astimezone(UTC)

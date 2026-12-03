"""The stored states of installations, runs, routes and the other records, via the contract.

``vonk_agent_protocol.state_machines`` is the one definition of these words.  A
model that carries one validates through the ``*Field`` types below, so a row
written before a rename is adopted as the word it means now (the contract's
:data:`MACHINE_ALIASES` is the one table for that) and nothing here spells a word.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, overload

from pydantic import BeforeValidator

from vonk_agent_protocol.state_machines import (
    CatalogSyncState,
    CertificateState,
    DistributionAssignmentState,
    EnrollmentGrantState,
    InstallationNodeState,
    InstallationState,
    ModelFileState,
    ReservationState,
    RoutePublicationState,
    RouteState,
    RunState,
    adopt_machine_state,
    machine_adopter,
)
from vonk_agent_protocol.wire_model import WireEnum

if TYPE_CHECKING:
    from sqlalchemy.orm import QueryableAttribute
    from sqlalchemy.sql.elements import ColumnElement

InstallationStateField = Annotated[
    InstallationState, BeforeValidator(machine_adopter(InstallationState))
]
InstallationNodeStateField = Annotated[
    InstallationNodeState, BeforeValidator(machine_adopter(InstallationNodeState))
]
DistributionAssignmentStateField = Annotated[
    DistributionAssignmentState,
    BeforeValidator(machine_adopter(DistributionAssignmentState)),
]
RunStateField = Annotated[RunState, BeforeValidator(machine_adopter(RunState))]
RouteStateField = Annotated[RouteState, BeforeValidator(machine_adopter(RouteState))]
RoutePublicationStateField = Annotated[
    RoutePublicationState, BeforeValidator(machine_adopter(RoutePublicationState))
]
CertificateStateField = Annotated[
    CertificateState, BeforeValidator(machine_adopter(CertificateState))
]
EnrollmentGrantStateField = Annotated[
    EnrollmentGrantState, BeforeValidator(machine_adopter(EnrollmentGrantState))
]
ModelFileStateField = Annotated[
    ModelFileState, BeforeValidator(machine_adopter(ModelFileState))
]
CatalogSyncStateField = Annotated[
    CatalogSyncState, BeforeValidator(machine_adopter(CatalogSyncState))
]
ReservationStateField = Annotated[
    ReservationState, BeforeValidator(machine_adopter(ReservationState))
]

#: An installation that holds (or is about to hold) files on a Spark.
INSTALLATION_ACTIVE: tuple[InstallationState, ...] = (
    InstallationState.PLANNED,
    InstallationState.INSTALLING,
    InstallationState.INSTALLED,
    InstallationState.PARTIAL,
)
#: A run that owns capacity: it has not stopped, failed or been lost.
RUN_LIVE: tuple[RunState, ...] = (
    RunState.PLANNED,
    RunState.STARTING,
    RunState.RUNNING,
    RunState.STOPPING,
)
#: A run nothing wants whose process only its Spark's Stop proves gone.
ENDED_UNPROVEN: tuple[RunState, ...] = (RunState.FAILED, RunState.LOST)
#: Distribution assignments whose objects are still protected from collection: a
#: lapsed grant is renewed by the next attempt, a revoked one is not.
DISTRIBUTION_HELD: tuple[DistributionAssignmentState, ...] = (
    DistributionAssignmentState.ACTIVE,
    DistributionAssignmentState.EXPIRED,
)


@overload
def rank_installed(state: str) -> bool: ...


@overload
def rank_installed(state: QueryableAttribute[str]) -> ColumnElement[bool]: ...


def rank_installed(state: object) -> object:
    """The one test that an installation rank is installed on its Spark.

    Takes a rank's stored state (a Python test) or ``InstallationNode.state``
    (a SQL filter), so every reader asks the same question.
    """

    return state == InstallationNodeState.INSTALLED


@overload
def reservation_live(state: str) -> bool: ...


@overload
def reservation_live(state: QueryableAttribute[str]) -> ColumnElement[bool]: ...


def reservation_live(state: object) -> object:
    """The one test that a reservation is not history (anything but released).

    Takes a stored state (a Python test) or ``ResourceReservation.state`` (a SQL
    filter). Released rows are kept 24 h as history; admission locks only live ones.
    Admission reads released rows (memory credit) and run admission may revive one
    (profile memory repair rewrites a released claim to promised): that row is
    unlocked, a concurrent retention delete then fails as a stale write, a wait
    that heals on the next attempt.
    """

    return state != ReservationState.RELEASED


def read_state[E: WireEnum](machine: type[E], stored: str) -> E:
    """The member a stored word means, adopting an old spelling; a foreign word is refused."""

    adopted = adopt_machine_state(machine, stored)
    if adopted is None:
        raise ValueError(f"unknown {machine.__name__} word: {stored!r}")
    return adopted

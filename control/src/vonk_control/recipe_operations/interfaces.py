"""Interfaces for digest-bound recipe operations."""

from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime
from typing import Literal, Protocol

from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.wire_model import OperationProgress
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.recipe_operation import RecipeOperationAdapter
from vonk_control.models.operations import AgentOperation
from vonk_control.recipe_operations.lifecycle_contract import RecipeLifecycleResult
from vonk_control.recovery_policy import FailureKind
from vonk_control.strict_json import serialize_json_value


class AgentJobQueue(Protocol):
    def enqueue_in_session(
        self,
        session: Session,
        parent_job_id: str,
        node_id: str,
        operation: str,
        authority_revision: str,
        payload: object,
        *,
        operation_id: str,
    ) -> AgentOperation: ...

    def notify_available(self) -> None: ...


@dataclass(frozen=True, slots=True)
class RecipeOperationView:
    id: str
    kind: str
    owner_id: str
    state: str
    plan_digest: str
    nodes: tuple[str, ...]
    lifecycle_result: RecipeLifecycleResult | None
    retry_due_at: datetime | None = None
    status_reason: str | None = None
    progress: OperationProgress | None = None
    #: Advisory: this operation's own wait stopped making measured progress.
    stalled: bool = False

    @property
    def result(self) -> object:
        """Serialize the canonical result for the public JSON response."""
        return (
            None
            if self.lifecycle_result is None
            else serialize_json_value(self.lifecycle_result)
        )


@dataclass(frozen=True, slots=True)
class UndispatchedStopView(RecipeOperationView):
    """An accepted Stop that was kept, not dispatched, by this call.

    The wake-up it scheduled is the only progress; callers measuring progress
    read the type instead of re-reading the row.
    """

    @classmethod
    def of(cls, view: RecipeOperationView) -> UndispatchedStopView:
        return cls(**{f.name: getattr(view, f.name) for f in fields(view)})


@dataclass(frozen=True, slots=True)
class IssuedWorkloadReconciliation:
    job_id: str
    kind: str
    owner_id: str
    plan_digest: str
    payload_digests: tuple[str, ...]
    failure_kind: FailureKind
    observe_due_at: datetime
    observation_deadline: datetime


@dataclass(frozen=True, slots=True)
class RecipeRunRankStatus:
    node_id: str
    rank: int
    role: str
    state: str
    observed_at: datetime
    age_seconds: float
    fresh: bool


@dataclass(frozen=True, slots=True)
class RecipeRunRecoveryOwner:
    operation_id: str
    kind: Literal[WireAgentOperation.RECIPE_START, WireAgentOperation.RECIPE_STOP]
    state: str  # a word of the core vocabulary


@dataclass(frozen=True, slots=True)
class RecipeRunStatus:
    id: str
    alias: str
    state: str
    route_state: str
    healthy: bool
    ranks: tuple[RecipeRunRankStatus, ...]
    run_generation: int
    observation_deadline_at: datetime | None
    route_error: str | None
    route_next_attempt_at: datetime | None
    route_recovery_pending: bool
    recovery_owners: tuple[RecipeRunRecoveryOwner, ...]
    #: The ranks are exactly the run's accepted membership.
    exact_ranks: bool
    #: The run only hosts one-shot jobs: no service container, no route.
    one_shot: bool


class RecipeRunStatusReader(Protocol):
    """The one lifecycle read Run/Switch observation needs: a run's status."""

    def run_status(self, run_id: str) -> RecipeRunStatus: ...


new_recipe_job = RecipeOperationAdapter.new_job


_TERMINAL_JOB_STATES = frozenset(
    job_states.words(
        LifecycleState.SUCCEEDED, LifecycleState.FAILED, LifecycleState.CANCELLED
    )
)

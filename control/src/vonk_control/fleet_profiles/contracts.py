"""Contracts for Fleet profiles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar, Literal, Protocol

from pydantic import ValidationError
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    SecurityRefusalReason,
    WaitReason,
)
from vonk_agent_protocol.outcome import (
    InvalidRequestError,
    SecurityRefusalError,
    UnknownOutcomeError,
)
from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_agent_protocol.reason_codes.runs import SupersedeCode
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileIntendedConfiguration,
)
from vonk_control.fleet_profile_contract.assessment import FleetProfileReason
from vonk_control.fleet_profile_contract.definitions import (
    FleetProfileAssignment,
    FleetProfileDefinition,
)
from vonk_control.fleet_profile_contract.effects import FleetProfileEffects
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.fleet_profile_contract.vocabulary import (
    FleetProfileAssignmentState,
    FleetProfileSupersedeCode,
)
from vonk_control.lifecycle.evidence import Residue
from vonk_control.models.execution import RecipeInstallation, RecipeRun
from vonk_control.models.mapping import ClusterMapping
from vonk_control.operations.blockers import OperationBlocker, make_blocker
from vonk_control.preparation_contract import RuntimeImageIdentity
from vonk_control.run_switch_contract.plans import RunSwitchAssessment
from vonk_control.run_switch_operations.errors import RunSwitchOperationConflict
from vonk_control.storage_demands import StorageRelief
from vonk_control.waits.contract import QueueWait


class PreparationStarter(Protocol):
    """Start (or find) the durable preparation of one exact recipe revision.

    The Controller prepares what a load needs by itself: the model download and
    the runtime image build.  The starter is idempotent for one revision and
    returns the reasons the preparation is not finished yet, so the load can
    say what it is waiting for.
    """

    def __call__(
        self, recipe_revision_id: str, *, actor: str, application_id: str | None = None
    ) -> Sequence[OperationBlocker]: ...


class PreparationProgress(Protocol):
    """When the preparation a load asked for last made progress, if it is working.

    A load waiting on a preparation that progresses is waiting, not stalled.
    """

    def __call__(
        self, recipe_revision_id: str, *, application_id: str | None = None
    ) -> datetime | None: ...


class StorageReliefProvider(Protocol):
    """Ask for free disk on one Spark for a load that was refused for lack of it.

    ``missing_bytes`` is the load's shortfall as its admission measured it.
    Returns the named reason to show on the waiting load, or ``None`` when the
    Spark's free space cannot be read.
    """

    def __call__(
        self,
        node_id: str,
        missing_bytes: int,
        *,
        source: str,
        subject: str,
        reason: str,
    ) -> StorageRelief | None: ...


class PreparationCanceller(Protocol):
    """Cancel the pending preparation one exact recipe revision still runs.

    Returns the ids of the operations it asked to cancel. A preparation another
    accepted consumer still needs is left alone by its owner.
    """

    def __call__(
        self,
        recipe_revision_id: str,
        *,
        actor: str,
        reason: str,
        application_id: str | None = None,
    ) -> Sequence[str]: ...


class _AssessmentProvider(Protocol):  # noqa: PYI046 -- used by service composition
    def __call__(
        self,
        session: Session,
        assignment: FleetProfileAssignment,
        expected_nodes: tuple[str, ...],
        /,
        *,
        allow_pending_cache_rebuild: bool,
        expected_runtime_image: RuntimeImageIdentity | None,
        excluded_profile_application_ids: tuple[str, ...],
        planned_ports: frozenset[tuple[str, int]],
        kept_run_ids: frozenset[str],
        replaced_run_ids: frozenset[str],
        own_run_id: str | None,
    ) -> RunSwitchAssessment | Residue: ...


@dataclass(frozen=True)
class _ProfileControlEffects:
    """One SQL-owned reconciliation projection for review and admission."""

    states: dict[str, _AssignmentState]
    effects: FleetProfileEffects
    changed_nodes: set[str]
    unavailable_assignment_ids: set[str]
    switch_needed: bool
    reasons: list[FleetProfileReason]


@dataclass(frozen=True)
class _SelectedProfileSnapshot:
    generation: int
    profile_id: str
    profile_revision: int
    application_id: str
    roster_node_ids: tuple[str, ...]
    roster_digest: str
    actor: str
    intended: FleetProfileIntendedConfiguration
    plan: FleetProfilePreview
    wait: QueueWait | None = None


class FleetProfileConflict(RuntimeError):
    """A Fleet profile is invalid, stale, or cannot be safely applied.

    What a retry does with it is its one disposition
    (``failures.classification.disposition``); a conflict that ends the
    application ``superseded`` names its ``supersede_code``.
    """

    supersede_code: ClassVar[FleetProfileSupersedeCode] = (
        SupersedeCode.EFFECTS_CHANGED_DURING_ADMISSION
    )


class FleetProfileInvalid(InvalidRequestError, FleetProfileConflict):
    """The request, or what it names, is out of contract or conflicts with the
    stored profile state; the caller corrects it and asks again."""

    code = ProfileReasonCode.REQUEST_INVALID


class FleetProfileAliasTaken(FleetProfileInvalid):
    """A name an external model serves cannot be a profile assignment's name."""

    code = ProfileReasonCode.ALIAS_TAKEN


class FleetProfileRevisionConflict(FleetProfileInvalid):
    """A save named a revision other than the stored one; nothing was written."""

    code = ProfileReasonCode.REVISION_CONFLICT


class FleetProfileDefinitionUnavailable(FleetProfileInvalid):
    """A damaged draft must be replaced before it can authorize new effects."""

    code = ProfileReasonCode.DEFINITION_UNAVAILABLE


class FleetProfileUnavailable(UnknownOutcomeError, FleetProfileConflict):
    """Persisted bookkeeping or evidence that cannot settle the outcome here."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value


class FleetProfileUnsupportedStore(InvalidRequestError, RuntimeError):
    """The database dialect cannot hold Fleet profile selection."""


class FleetProfileChildPlanBlocked(UnknownOutcomeError, RunSwitchOperationConflict):
    """The exact accepted child waits for a recoverable admission observation."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    #: A live owner or dependency holds the work: a wait, never a spent retry.
    disposition = Disposition.WAIT

    def __init__(
        self,
        *args: object,
        reason: WaitReason = WaitReason.OBSERVATION_UNAVAILABLE,
        shortfalls: tuple[tuple[str, int, int], ...] = (),
        ending: tuple[OperationBlocker, ...] = (),
        blockers: tuple[OperationBlocker, ...] = (),
    ) -> None:
        super().__init__(*args, reason=reason)
        #: ``(node_id, missing bytes, required free bytes)`` for each Spark the
        #: child waits for disk on; the wait asks the storage collector for the
        #: missing bytes (``_disk_shortfalls``).
        self.shortfalls = shortfalls
        self.blockers = blockers
        #: The plan's blockers no wait can clear (``ENDING_BLOCKER_CODES``):
        #: the child is then a definite failure, and its load ends failed with
        #: them instead of waiting.
        self.ending = ending
        if ending:
            self.disposition = Disposition.FAIL


class FleetProfileAdmissionBusy(UnknownOutcomeError, FleetProfileConflict):
    """A transient admission owner must finish before the plan can be bound.

    ``holder`` names the kind of work that holds the Spark's admission lock when
    that is known, so the wait says what it is waiting for.
    """

    #: A live owner or dependency holds the work: a wait, never a spent retry.
    disposition = Disposition.WAIT

    code = ProfileReasonCode.ADMISSION_BUSY

    def __init__(
        self,
        message: str,
        *,
        holder: str | None = None,
        reason: WaitReason = WaitReason.OBSERVATION_UNAVAILABLE,
    ) -> None:
        super().__init__(message, reason=reason)
        self.holder = holder


class FleetProfileAdmissionDefect(InvalidRequestError, FleetProfileConflict):
    """An internal contract or database constraint refused admission: the load
    fails at once with evidence and is never retried as it stands."""

    code = ProfileReasonCode.ADMISSION_DEFECT

    def __init__(self, *args: object) -> None:
        super().__init__(*args, reason=InvalidRequestReason.CONFLICT)


class FleetProfileAdmissionEffectBusy(UnknownOutcomeError, FleetProfileConflict):
    """A live effect owner must finish before a superseding plan can bind.

    ``shortfalls`` holds ``(node_id, missing_bytes, required_free_bytes)``
    (``_disk_shortfalls``) when the wait is for
    disk on named Sparks that eviction may free: the parked load then asks the
    storage collector for exactly that, so the wait ends by itself, or in a
    typed refusal when nothing more can be freed.
    """

    #: A live owner or dependency holds the work: a wait, never a spent retry.
    disposition = Disposition.WAIT

    code = ProfileReasonCode.ADMISSION_EFFECT_BUSY

    def __init__(
        self,
        *args: object,
        reason: WaitReason = WaitReason.OBSERVATION_UNAVAILABLE,
        shortfalls: tuple[tuple[str, int, int], ...] = (),
    ) -> None:
        super().__init__(*args, reason=reason)
        self.shortfalls = shortfalls


class FleetProfilePortPromiseConflict(FleetProfileAdmissionEffectBusy):
    """A plan assumption was taken (``ConstraintReplan``): most often a port a
    live load holds, or one port promised twice.

    A visible wait that ends by planning the load again: the fresh review
    counts what was taken and chooses again.
    """

    code = ProfileReasonCode.ADMISSION_EFFECT_BUSY


class FleetProfileResourceRecheckUnavailable(FleetProfileAdmissionEffectBusy):
    """The resource recheck under the admission fence failed for a named cause."""

    code = ProfileReasonCode.RESOURCE_RECHECK_UNAVAILABLE


class FleetProfileStalePlanConflict(InvalidRequestError, FleetProfileConflict):
    """Admission refused because the caller's reviewed plan is no longer current."""

    code = ProfileReasonCode.STALE_PLAN
    supersede_code = SupersedeCode.EFFECTS_CHANGED_DURING_ADMISSION

    def __init__(
        self,
        *args: object,
        reason: InvalidRequestReason = InvalidRequestReason.SUPERSEDED,
    ) -> None:
        super().__init__(*args, reason=reason)


class FleetProfileRecheckContractDefect(FleetProfileStalePlanConflict):
    """The resource recheck could not combine the reviewed assessment with
    current facts into a valid contract: stale for a stored review, a defect
    for a plan reviewed afresh."""


class FleetProfileReviewStale(FleetProfileStalePlanConflict):
    """The reviewed effects differ from the current plan; nothing was accepted."""

    code = ProfileReasonCode.REVIEW_STALE
    supersede_code = SupersedeCode.EFFECTS_CHANGED_DURING_ADMISSION


class _FleetProfileSupersededIntentConflict(FleetProfileStalePlanConflict):
    """A later accepted intent owns an overlapping workload effect scope."""

    supersede_code = SupersedeCode.SUPERSEDED_BY_INTENT


class FleetProfileSelectionLost(FleetProfileStalePlanConflict):
    """A retry has no current selection to continue (it moved or was replaced).

    Waiting cannot give it one back; the retry's parent no longer owns the
    selected profile, so adopting it would undo a newer load.
    """

    code = ProfileReasonCode.SELECTION_LOST
    supersede_code = SupersedeCode.EFFECTS_CHANGED_DURING_ADMISSION


class FleetProfilePermissionDenied(SecurityRefusalError, PermissionError):
    """Current user authority cannot authorize this profile request."""

    def __init__(
        self,
        *args: object,
        reason: SecurityRefusalReason = SecurityRefusalReason.PERMISSION_DENIED,
    ) -> None:
        super().__init__(*args, reason=reason)


class _FleetProfileRecoveryBindingConflict(UnknownOutcomeError, FleetProfileConflict):
    """Recovery cannot adopt the currently available artifact identity."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    def __init__(
        self,
        *args: object,
        reason: WaitReason = WaitReason.OBSERVATION_UNAVAILABLE,
    ) -> None:
        super().__init__(*args, reason=reason)


class SavedProfileDocument(FleetProfileDefinition):
    """Content identity of one persisted saved profile, without live projections."""

    schema_version: Literal[2] = 2
    id: str
    number: int
    revision: int


def planner_contract_defect(
    assignment_id: str, error: ValidationError
) -> FleetProfileAdmissionDefect:
    """Translate a planner contract defect at the profile admission boundary."""
    return FleetProfileAdmissionDefect(
        make_blocker(
            ProfileReasonCode.ADMISSION_DEFECT,
            f"Planner contract failed for assignment {assignment_id}: {error}",
        ).detail
    )


class _AssignmentState:
    current_state: FleetProfileAssignmentState
    mapping: ClusterMapping | None
    installation: RecipeInstallation | None
    run: RecipeRun | None
    installation_ready: bool

    def __init__(
        self,
        *,
        current_state: FleetProfileAssignmentState,
        mapping: ClusterMapping | None,
        installation: RecipeInstallation | None,
        run: RecipeRun | None,
        installation_ready: bool = False,
    ) -> None:
        self.current_state = current_state
        self.mapping = mapping
        self.installation = installation
        self.run = run
        self.installation_ready = installation_ready

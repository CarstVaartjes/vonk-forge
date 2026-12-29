"""The documents a generic ``Job`` row stores, one contract per job kind.

``jobs.payload`` and ``jobs.result`` hold a different document for each ``kind``
(a recipe operation parent, a Run/Switch operation, a cache update batch, an
availability operation, an agent upgrade rollout ...).  This module defines the
documents that have no other home; the ones a feature already owns
(``RunSwitchOperationResult``, ``RecipeUpdateDocument`` ...) are bound to their
kind in :mod:`vonk_control.stored.columns`.

A kind nothing registers (the generic ``JobService`` queue, which no production
code enqueues into) keeps its document opaque: see :class:`GenericJobDocument`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
)
from vonk_forge_contracts import RecipeDefinition

from vonk_agent_protocol.build_import import (
    RecipeBuildCleanupRequest,
    RecipeBuildRequest,
)
from vonk_agent_protocol.identifiers import Digest
from vonk_agent_protocol.integer_domains import (
    MAX_DATABASE_BIGINT,
    MAX_DATABASE_INTEGER,
)
from vonk_agent_protocol.recipe_jobs import RecipeJobRunRequest
from vonk_agent_protocol.recipe_operations import (
    RecipeInstallPayload,
    RecipeReconcilePayload,
    RecipeStartPayload,
    RecipeStopPayload,
    RecipeUninstallPayload,
)
from vonk_agent_protocol.state_machines import RouteState
from vonk_agent_protocol.wire_model import OperationProgress
from vonk_control.distribution.assignment_contract import NodeDistributionAssignment
from vonk_control.fleet_profiles.stop_contract import (
    JobRunStopScope,
    OfflineStopIntent,
    ProfileStopOwnerBinding,
)
from vonk_control.identifiers import UuidId
from vonk_control.lifecycle.evidence import BookkeepingReason
from vonk_control.mapping_parameters import EngineArgumentValue
from vonk_control.operations.blockers import OperationBlocker
from vonk_control.operations.contract import AvailabilityOperationFailure
from vonk_control.recipe_image_availability.availability_contract import (
    RecipeImageAvailabilityArtifact,
    RecipeImageAvailabilityState,
)
from vonk_control.recipe_operations.availability_intent import (
    RecipeAvailabilityIntent,
    RecipeBuildDependency,
)
from vonk_control.recipe_operations.lifecycle_contract import (
    RecipeOperationCancellationResult,
)
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_contract.plans import RunSwitchPlan
from vonk_control.run_switch_contract.progress import RunSwitchMemberReceipt
from vonk_control.run_switch_contract.requests import (
    RunSwitchApplyRequest,
    RunSwitchCleanupApplyRequest,
    RunSwitchProfileStopScope,
    RunSwitchReconciliationAuthority,
    RunSwitchStopApplyRequest,
)
from vonk_control.run_switch_contract.vocabulary import (
    RunSwitchAction,
    RunSwitchOperationKind,
    RunSwitchPhaseKind,
)
from vonk_control.runtime_image_preparation.contracts import (
    RuntimeImageReceipt,
    RuntimeImageReferenceIntent,
)
from vonk_control.stored.json_values import ExternalPassthrough
from vonk_control.strict_json import StrictJSONModel

NodeText = Annotated[str, StringConstraints(min_length=1, max_length=128)]

#: A kind with no registered contract.
GenericJobDocument = Annotated[
    JsonValue,
    ExternalPassthrough(
        "The generic job queue (JobService) is kind-agnostic: the handler a "
        "worker registers for a kind defines its document, and the Controller "
        "registers none, so a row of an unregistered kind keeps its document "
        "verbatim and reads as unknown."
    ),
]


class _Document(StrictJSONModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


def controller_recipe_document(document: StrictJSONModel) -> JsonValue:
    """Persist Controller recipe state with every default and explicit null.

    These mutable parents and recovery/authorization contexts are not agent
    messages. Keep the full typed document; agent payloads and receipts use
    their canonical wire encoder at egress.
    """
    return document.model_dump(
        mode="json", exclude_none=False, exclude_unset=False, exclude_defaults=False
    )


# ------------------------------------------------- recipe operation parents


class _PhaseOperation(_Document):
    """One agent order a parent queued, in the phase it runs."""

    operation_id: UuidId
    node_id: NodeText


class InstallPhaseOperation(_PhaseOperation):
    payload: RecipeInstallPayload


class StartPhaseOperation(_PhaseOperation):
    payload: RecipeStartPayload


class StopPhaseOperation(_PhaseOperation):
    payload: RecipeStopPayload


class UninstallPhaseOperation(_PhaseOperation):
    payload: RecipeUninstallPayload


class ReconcilePhaseOperation(_PhaseOperation):
    payload: RecipeReconcilePayload


class JobRunPhaseOperation(_PhaseOperation):
    payload: RecipeJobRunRequest


class BuildPhaseOperation(_PhaseOperation):
    payload: RecipeBuildRequest


class BuildCleanupPhaseOperation(_PhaseOperation):
    payload: RecipeBuildCleanupRequest


class RecoveryStartItem(_Document):
    node_id: NodeText
    payload: RecipeStartPayload


class DistributedRecoveryMarker(_Document):
    """What a recovery Stop remembers so the Start it interrupted can be re-issued."""

    schema_version: Literal[1]
    failed_rank: int = Field(ge=0, le=MAX_DATABASE_INTEGER)
    # Request identities bind the timestamp spelling as well as its instant.
    # JSON's date-time format does not authorize rewriting a persisted string.
    deadline: Annotated[str, Field(json_schema_extra={"format": "date-time"})]
    start_phases: list[list[RecoveryStartItem]] | None = None

    @field_validator("deadline")
    @classmethod
    def aware_deadline(cls, value: str) -> str:
        if datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError("recovery deadline must include a timezone")
        return value


class _RecipeParent(_Document):
    schema_version: Literal[1]
    owner_kind: Literal["installation", "run", "recipe-build", "artifact-job"]
    owner_id: str = Field(min_length=1, max_length=128)
    plan_digest: Digest
    workload_intent_ordinal: int | None = Field(
        le=MAX_DATABASE_INTEGER, default=None, ge=1
    )
    execution_mode: Literal["one-shot-jobs"] | None = None


class RecipeInstallParent(_RecipeParent):
    phases: list[list[InstallPhaseOperation]] | None = None


class RecipeStartParent(_RecipeParent):
    phases: list[list[StartPhaseOperation]] | None = None
    start_deadline: AwareDatetime | None = None
    start_anchored_at: AwareDatetime | None = None
    recovery: DistributedRecoveryMarker | None = None


class ProfilePartialStop(_Document):
    """The reachable ranks a profile Stop reaches and the ranks it cannot."""

    target_node_ids: list[NodeText] = Field(min_length=1, max_length=32)
    missing_node_ids: list[NodeText] = Field(min_length=1, max_length=31)


class ServiceRunStopReview(_Document):
    """The exact service Stop accepted before its route withdrawal claim."""

    stage: Literal["accepted", "withdrawal-claimed", "dispatched"]
    route_state: RouteState
    run_generation: int = Field(ge=1, le=MAX_DATABASE_BIGINT)
    target_node_ids: list[NodeText] = Field(min_length=1, max_length=32)
    missing_node_ids: list[NodeText] = Field(max_length=31)
    profile_target_node_ids: list[NodeText] | None = Field(
        default=None, min_length=1, max_length=32
    )
    profile_application_id: UuidId | None = None
    profile_stop_owner: ProfileStopOwnerBinding | None = None
    exact_payloads: dict[NodeText, RecipeStopPayload] | None = Field(
        default=None, min_length=1, max_length=32
    )
    stop_order: list[NodeText] | None = Field(default=None, min_length=1, max_length=32)


class RecipeStopParent(_RecipeParent):
    offline_stop_intent: OfflineStopIntent | None = None
    service_stop_review: ServiceRunStopReview | None = None
    phases: list[list[StopPhaseOperation]] | None = None
    recovery: DistributedRecoveryMarker | None = None
    profile_partial_stop: ProfilePartialStop | None = None
    job_run_stop_authorization: JobRunStopScope | None = None


class RecipeUninstallParent(_RecipeParent):
    phases: list[list[UninstallPhaseOperation]] | None = None


class RecipeReconcileParent(_RecipeParent):
    phases: list[list[ReconcilePhaseOperation]] | None = None
    reconciliation_authority: RunSwitchReconciliationAuthority | None = None


class RecipeJobRunParent(_RecipeParent):
    phases: list[list[JobRunPhaseOperation]] | None = None


class RecipeJobActivateParent(_RecipeParent):
    # The profile load whose run-switch activated this job run, if any.
    profile_application_id: UuidId | None = None


class RecipeBuildParent(_RecipeParent):
    phases: list[list[BuildPhaseOperation]] | None = None
    build_intent: RecipeBuildIntent | None = None
    force_rebuild: bool | None = None
    prebuilt_image: str | None = Field(default=None, min_length=1, max_length=512)
    prebuilt_node_id: NodeText | None = None
    # The claim a Controller process holds on a prebuilt pull, renewed on a lease.
    prebuilt_claim_owner: str | None = Field(default=None, min_length=1, max_length=256)
    prebuilt_claim_until: str | None = Field(default=None, min_length=1, max_length=64)


class RecipeBuildCleanupParent(_RecipeParent):
    phases: list[list[BuildCleanupPhaseOperation]] | None = None
    build_cancellation: RecipeOperationCancellationResult | None = None


# --------------------------------------------------------- Run/Switch parents


class RunSwitchRunIntent(_Document):
    type: Literal["run"]
    request: RunSwitchApplyRequest


class RunSwitchStopIntent(RunSwitchStopApplyRequest):
    type: Literal["stop"]


class RunSwitchCleanupIntent(RunSwitchCleanupApplyRequest):
    type: Literal["cleanup"]


class RunSwitchProfileStopIntent(_Document):
    type: Literal["profile-stop"]
    run_id: UuidId
    profile_stop_scope: RunSwitchProfileStopScope


RunSwitchIntent = Annotated[
    RunSwitchRunIntent
    | RunSwitchStopIntent
    | RunSwitchCleanupIntent
    | RunSwitchProfileStopIntent,
    Field(discriminator="type"),
]


class RunSwitchJobPayload(_Document):
    """The reviewed plan, the request that asked for it and the live progress."""

    schema_version: Literal[2]
    operation_kind: RunSwitchOperationKind
    action: RunSwitchAction
    plan_digest: Digest
    plan: RunSwitchPlan
    intent: RunSwitchIntent | None = None
    progress: RunSwitchOperationResult
    workload_intent_ordinal: int | None = Field(
        le=MAX_DATABASE_INTEGER, default=None, ge=1
    )
    retry_of: UuidId | None = None


# ---------------------------------------------- image availability operation


class RuntimeTelemetryProjection(_Document):
    engine: str
    engine_version: str | None = None
    metrics_format: str | None = None
    metrics_path: str | None = None


class RuntimeArgument(_Document):
    name: str = Field(min_length=1, max_length=64)
    value: EngineArgumentValue | None = None
    setting: str | None = None


class RuntimeEnvironmentEntry(_Document):
    name: str = Field(min_length=1, max_length=128)
    value: str | int | bool | float


class WritablePath(_Document):
    name: str
    path: str
    persistent: bool


class AvailabilityRuntime(_Document):
    """The runtime projection an availability operation prepares an image for.

    The compiled adapter fields appear once the runtime is resolved; an
    operation that only reuses a cached image carries the identity subset.
    """

    interface: str
    architecture: str
    adapter: str | None = None
    adapter_version: int | None = None
    telemetry: RuntimeTelemetryProjection | None = None
    image: str | None = None
    entrypoint: list[str] | None = None
    arguments: list[RuntimeArgument] | None = None
    environment: list[RuntimeEnvironmentEntry] | None = None
    writable_paths: list[WritablePath] | None = None
    placement_environment: dict[str, str] | None = None
    image_bytes: int | None = Field(default=None, ge=0)
    build_input_sha256: Digest | None = None
    input_intent_sha256: Digest | None = None
    builder_node_id: NodeText | None = None
    recipe_revision_id: str | None = Field(default=None, min_length=1, max_length=128)


class AvailabilityModelChild(_Document):
    """The model-cache child an availability operation waits on, as last seen."""

    id: UuidId
    state: RecipeImageAvailabilityState
    request_key: UuidId | None = None
    artifact_set_sha256: Digest | None = None
    plan_digest: Digest | None = None
    model_content_digests: list[Digest] | None = None
    artifacts: list[RecipeImageAvailabilityArtifact] | None = None
    progress: OperationProgress | None = None
    failure: AvailabilityOperationFailure | None = None


class AvailabilityRetry(_Document):
    automatic_attempts: int = Field(ge=0)
    operator_retries: int = Field(ge=0)


class AvailabilitySupersession(_Document):
    code: str = Field(pattern=r"^[a-z][a-z0-9_.:-]{0,95}$")
    recipe_revision_id: str = Field(min_length=1, max_length=128)
    superseded_at: AwareDatetime


class AvailabilityJobPayload(_Document):
    """One image-availability operation: intent, identity, progress and what it holds."""

    schema_version: Literal[2]
    kind: Literal["recipe.image.availability.v2"]
    request: RecipeAvailabilityIntent
    recipe_revision_id: str = Field(min_length=1, max_length=128)
    recipe_content_sha256: Digest
    effective_execution_key: Digest | None = None
    model_digest: str | None = None
    build_input_sha256: Digest | None = None
    identity_key: Digest | None = None
    recipe: RecipeDefinition
    runtime: AvailabilityRuntime
    force_rebuild: bool
    progress: OperationProgress
    retry: AvailabilityRetry
    claim_owner: str | None = Field(default=None, max_length=128)
    claim_until: AwareDatetime | None = None
    stage: Literal["available"] | None = None
    image_result: RuntimeImageReceipt | None = None
    image_reference_intent: RuntimeImageReferenceIntent | None = None
    model_child: AvailabilityModelChild | None = None
    failure: AvailabilityOperationFailure | None = None
    blockers: list[OperationBlocker] | None = Field(default=None, max_length=16)
    build_dependency: RecipeBuildDependency | None = None
    cancellation: RecipeOperationCancellationResult | None = None
    prebuilt_pull: bool | None = None
    removal_fence: UuidId | None = None
    removal_archives: list[Digest] | None = None
    supersession: AvailabilitySupersession | None = None
    #: The profile load this preparation works for, when it is foreground.
    #: Background and prefetch preparations carry no load and yield to pending loads.
    profile_application_id: str | None = Field(
        default=None, min_length=1, max_length=128
    )
    #: When this preparation, or a child working for it, last made progress.
    progress_advanced_at: AwareDatetime | None = None


class AvailabilityUnknownEnd(_Document):
    """An ended owner whose execution intent could not be re-derived.

    Contains no lease, dependency or publication authority. It is evidence of
    ending, never an alternate executable preparation payload.
    """

    residue: BookkeepingReason
    claim_owner: None = None
    claim_until: None = None


class AvailabilityJobResult(_Document):
    """The image an availability operation produced, with its model child."""

    schema_version: Literal[2]
    recipe_content_sha256: Digest
    model_digest: str | None = None
    build_input_sha256: Digest | None = None
    image_digest: str = Field(min_length=1, max_length=256)
    local_image_config_id: str | None = None
    oci_archive_sha256: Digest
    image_bytes: int = Field(ge=1)
    build_id: str | None = None
    model_child: AvailabilityModelChild | None = None


# --------------------------------------------------------- artifact distribution


class DistributionTransferProgress(_Document):
    phase: RunSwitchPhaseKind
    completed_bytes: int = Field(ge=0)
    total_bytes: int = Field(ge=0)
    total_bytes_known: bool
    members: list[RunSwitchMemberReceipt]


class DistributionJobIdentity(_Document):
    """Immutable accepted identity of one target-copy child."""

    plan_digest: Digest
    workload_intent_ordinal: int | None = Field(
        le=MAX_DATABASE_INTEGER, default=None, ge=1
    )
    phase: RunSwitchPhaseKind


class DistributionJobPayload(DistributionJobIdentity):
    """One target-copy child and its exact per-node content binding."""

    progress: DistributionTransferProgress
    cached_nodes: list[NodeText]
    target_order: list[NodeText]
    target_totals: dict[NodeText, int]
    assignments: dict[NodeText, NodeDistributionAssignment]


class EmptyJobResult(_Document):
    """A kind that records its outcome elsewhere stores no result document."""


class RecipeBuildIntent(StrictJSONModel):
    """The accepted producer's intent, independent of its current consumers."""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["independent", "dependency"]

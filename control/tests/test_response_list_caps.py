"""Response lists that grow with the fleet, catalog or history carry no count cap.

Only paginated pages (strictly bounded by a request ``limit``) and fixed
cardinality/structural contract lists may declare ``max_length``.  Anything
else is an unbounded list and is caught here before it can turn a large fleet
or catalog into a response validation failure.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated, Any, Union, get_args, get_origin

from pydantic import BaseModel

from vonk_control.contract_graph import _routes, schema_application
from vonk_control.model_cache.contract import (
    ModelCacheInventoryResponse,
    ModelCacheOperationsResponse,
    ModelCacheUpdatesResponse,
)

# (module, model, field) -> (allowed max_length, why this is paginated or fixed)
_ALLOWED: dict[tuple[str, str, str], tuple[int, str]] = {
    # Request-limit pagination: the endpoint caps its page size below this.
    (
        "vonk_control.artifact_jobs.contracts",
        "ArtifactJobListResponse",
        "jobs",
    ): (100, "ArtifactJobListResponse page is bounded by the request limit <= 100"),
    (
        "vonk_control.library.contract",
        "ModelLibraryResponse",
        "models",
    ): (512, "ModelLibraryResponse page is bounded by the request limit <= 512"),
    (
        "vonk_control.library.contract",
        "RecipeLibraryResponse",
        "recipes",
    ): (512, "RecipeLibraryResponse page is bounded by the request limit <= 512"),
    (
        "vonk_control.model_cache.contract",
        "ModelCacheInventoryResponse",
        "entries",
    ): (100, "ModelCacheInventoryResponse page is bounded by the request limit <= 100"),
    (
        "vonk_control.model_cache.contract",
        "ModelCacheOperationsResponse",
        "operations",
    ): (
        100,
        "ModelCacheOperationsResponse page is bounded by the request limit <= 100",
    ),
    (
        "vonk_control.model_cache.contract",
        "ModelCacheUpdatesResponse",
        "updates",
    ): (100, "ModelCacheUpdatesResponse page is bounded by the request limit <= 100"),
    (
        "vonk_control.operation_api.contracts",
        "JobDetailResponse",
        "targets",
    ): (100, "JobDetailResponse targets page is bounded by the request limit <= 100"),
    (
        "vonk_control.operation_api.contracts",
        "JobDetailResponse",
        "operations",
    ): (
        100,
        "JobDetailResponse operations page is bounded by the request limit <= 100",
    ),
    (
        "vonk_control.operation_api.contracts",
        "OperationsResponse",
        "operations",
    ): (100, "OperationsResponse page is bounded by the request limit <= 100"),
    (
        "vonk_control.operator_projection_api.contracts",
        "FleetLogResponse",
        "entries",
    ): (1000, "FleetLogResponse entries are bounded by the request lines <= 1000"),
    # Fixed MAX_BLOCKERS diagnostic snapshots (one typed list, never fleet-sized).
    (
        "vonk_control.failures.evidence",
        "FailureEvidenceBundle",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS diagnostic snapshot"),
    (
        "vonk_control.fleet_profile_contract.applications",
        "FleetProfileApplicationProgress",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS wait diagnostics"),
    (
        "vonk_control.fleet_profile_contract.review",
        "FleetProfileApplicationView",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS wait diagnostics"),
    (
        "vonk_control.library.contract",
        "LibraryLocalProgress",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS preparation wait diagnostics"),
    (
        "vonk_control.lifecycle_preflight_contract",
        "LifecyclePreflightCheckpoint",
        "child_waits",
    ): (16, "fixed MAX_BLOCKERS preflight wait diagnostics"),
    (
        "vonk_control.model_cache.contract",
        "ModelCacheOperatorResponse",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS wait diagnostics"),
    (
        "vonk_control.operation_api.contracts",
        "JobOperationResponse",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS wait diagnostics"),
    (
        "vonk_control.operation_api.contracts",
        "OperationDetailResponse",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS wait diagnostics"),
    (
        "vonk_control.recipe_image_availability.response_contract",
        "RecipeImageAvailabilityResponse",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS availability blockers"),
    (
        "vonk_control.run_switch_contract.operations",
        "RunSwitchOperation",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS wait diagnostics"),
    (
        "vonk_control.run_switch_contract.operations",
        "RunSwitchOperationResult",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS result diagnostics"),
    (
        "vonk_control.run_switch_contract.operations",
        "RunSwitchOperationResult",
        "refusal",
    ): (16, "fixed MAX_BLOCKERS refusal diagnostics"),
    (
        "vonk_control.run_switch_contract.phase_results",
        "RunSwitchModelDownloadPendingResult",
        "blockers",
    ): (16, "fixed MAX_BLOCKERS transfer wait diagnostics"),
    # Literal/enum cardinality or fixed structural contract lists.
    (
        "vonk_control.fleet_profile_contract.assessment",
        "FleetProfileAssignmentPreview",
        "actions",
    ): (7, "FleetProfileAction literal set has exactly seven actions"),
    (
        "vonk_control.fleet_projection.common",
        "FleetNode",
        "host_checks",
    ): (9, "HostCheck enum has exactly nine checks"),
    (
        "vonk_control.fleet_projection.host_checks",
        "HostCheckAdvice",
        "commands",
    ): (4, "fixed host-check advice command list"),
    (
        "vonk_control.fleet_projection.host_checks",
        "HostCheckAdvice",
        "undo",
    ): (4, "fixed host-check advice undo command list"),
    (
        "vonk_control.library.contract",
        "LibraryModelDisplay",
        "tags",
    ): (20, "inherited published ModelDisplay contract tag bound"),
    (
        "vonk_control.library.contract",
        "LibraryModelProjection",
        "actions",
    ): (4, "LibraryCacheAction literal cardinality is four"),
    (
        "vonk_control.library.contract",
        "LibraryRecipeProjection",
        "actions",
    ): (4, "LibraryCacheAction literal cardinality is four"),
    (
        "vonk_control.library.contract",
        "LibraryRecipeProjection",
        "model_selectors",
    ): (32, "RecipeDefinition models contract bound is 32"),
    (
        "vonk_control.library.contract",
        "ModelDetailResponse",
        "actions",
    ): (4, "LibraryCacheAction literal cardinality is four"),
    (
        "vonk_control.library.contract",
        "RecipeDetailResponse",
        "actions",
    ): (4, "LibraryCacheAction literal cardinality is four"),
    (
        "vonk_control.library.contract",
        "RecipeDetailResponse",
        "model_selectors",
    ): (32, "RecipeDefinition models contract bound is 32"),
    (
        "vonk_control.library.contract",
        "RecipeDetailResponse",
        "model_documents",
    ): (32, "RecipeDefinition models contract bound is 32"),
    (
        "vonk_control.operations.contract",
        "AvailabilityOperationFailure",
        "recovery_actions",
    ): (8, "AvailabilityRecoveryAction literal recovery set"),
    (
        "vonk_control.operations.contract",
        "OperationRecovery",
        "actions",
    ): (4, "OperationRecoveryAction literal cardinality is four"),
    (
        "vonk_control.operation_api.contracts",
        "OperationDetailResponse",
        "projection_issues",
    ): (2, "one projection issue per optional fact (progress and cancellation)"),
    (
        "vonk_control.run_switch_contract.operations",
        "RunSwitchOperationResult",
        "completed_phases",
    ): (16, "fixed run-switch phase set"),
    (
        "vonk_control.run_switch_contract.plans",
        "RunSwitchPlan",
        "phases",
    ): (16, "fixed run-switch phase plan limit"),
    # Inbound agent inventory contract carried on a Fleet response.
    (
        "vonk_control.fleet_projection.common",
        "InventoryState",
        "capabilities",
    ): (64, "inherited inbound agent inventory schema bound"),
    (
        "vonk_control.fleet_projection.common",
        "InventoryState",
        "network_interfaces",
    ): (16, "inherited inbound agent inventory schema bound"),
    (
        "vonk_control.fleet_projection.common",
        "InventoryState",
        "installations",
    ): (4096, "inherited inbound agent inventory schema bound"),
    (
        "vonk_control.fleet_projection.common",
        "InventoryState",
        "runs",
    ): (4096, "inherited inbound agent inventory schema bound"),
    (
        "vonk_control.fleet_projection.common",
        "InventoryState",
        "installation_bytes",
    ): (4096, "inherited inbound agent inventory schema bound"),
    # Compiled artifact-job contract cardinalities (job_limits.py bounds).
    (
        "vonk_control.artifact_jobs.contracts",
        "ArtifactJobTransportCapabilities",
        "reserved_input_names",
    ): (32, "fixed artifact-job contract input-name bound"),
    (
        "vonk_control.artifact_jobs.contracts",
        "OutputLimits",
        "allowed_media_types",
    ): (16, "fixed artifact-job output media-type contract bound"),
    (
        "vonk_control.compiled_artifact_contract",
        "ArtifactInputContract",
        "media_types",
    ): (16, "fixed compiled artifact input contract bound"),
    (
        "vonk_control.compiled_artifact_contract",
        "ArtifactInputContract",
        "slots",
    ): (32, "fixed MAX_INPUT_FILES artifact contract bound"),
    (
        "vonk_control.compiled_artifact_contract",
        "ArtifactOutputContract",
        "slots",
    ): (32, "fixed MAX_OUTPUT_FILES artifact contract bound"),
    (
        "vonk_control.compiled_artifact_contract",
        "ArtifactOutputLimits",
        "allowed_media_types",
    ): (16, "fixed artifact-job output media-type contract bound"),
    (
        "vonk_control.compiled_artifact_contract",
        "ArtifactSlotContract",
        "media_types",
    ): (16, "fixed artifact slot media-type contract bound"),
    (
        "vonk_control.compiled_artifact_contract",
        "ArtifactSlotContract",
        "extensions",
    ): (16, "fixed artifact slot extension contract bound"),
    (
        "vonk_control.compiled_artifact_contract",
        "CompiledArtifactContract",
        "parameters",
    ): (64, "fixed MAX_PARAMETERS artifact contract bound"),
    (
        "vonk_control.distribution.assignment_contract",
        "NodeDistributionAssignment",
        "objects",
    ): (4096, "fixed compiled distribution-object contract bound"),
}


def _unwrap(annotation: Any) -> Any:
    while True:
        origin = get_origin(annotation)
        if origin is Annotated:
            annotation = get_args(annotation)[0]
            continue
        if origin is Union and type(None) in get_args(annotation):
            annotation = next(
                item for item in get_args(annotation) if item is not type(None)
            )
            continue
        return annotation


def _collect(annotation: Any, models: set[type[BaseModel]]) -> None:
    annotation = _unwrap(annotation)
    origin = get_origin(annotation)
    if origin is Union:
        for item in get_args(annotation):
            _collect(item, models)
        return
    if origin in (list, tuple, dict):
        for item in get_args(annotation):
            _collect(item, models)
        return
    if isinstance(annotation, type) and hasattr(annotation, "model_fields"):
        if annotation in models:
            return
        models.add(annotation)
        for field in annotation.model_fields.values():
            _collect(field.annotation, models)


def _response_models() -> set[type[BaseModel]]:
    app = schema_application(browser_auth=True)
    models: set[type[BaseModel]] = set()
    for _path, route, _owner in _routes(app):
        if route.response_model is not None:
            _collect(route.response_model, models)
        for field in route.response_fields.values():
            _collect(field.field_info.annotation, models)
    # These three response contracts are exposed through the same model-cache
    # contract even when their page endpoints are owned by another surface.
    for model in (
        ModelCacheInventoryResponse,
        ModelCacheOperationsResponse,
        ModelCacheUpdatesResponse,
    ):
        _collect(model, models)
    return models


def _list_caps() -> Iterator[tuple[tuple[str, str, str], int]]:
    for model in sorted(
        _response_models(), key=lambda item: (item.__module__, item.__name__)
    ):
        if not model.__module__.startswith("vonk_control."):
            continue
        for name, field in model.model_fields.items():
            if get_origin(_unwrap(field.annotation)) not in (list, tuple):
                continue
            for constraint in field.metadata:
                max_length = getattr(constraint, "max_length", None)
                if max_length is not None:
                    yield (
                        (model.__module__, model.__name__, name),
                        max_length,
                    )


def test_response_list_count_caps_are_only_paginated_or_fixed_cardinality() -> None:
    found = dict(_list_caps())
    unexpected = {
        key: value
        for key, value in found.items()
        if key not in _ALLOWED or _ALLOWED[key][0] != value
    }
    assert not unexpected, (
        "Response list max_length caps must be removed when the list grows with "
        "the fleet, catalog or operational history; only paginated or "
        "fixed-cardinality fields may be allowlisted: "
        f"{unexpected}"
    )
    stale = sorted(set(_ALLOWED) - set(found))
    assert not stale, f"Remove stale response-list cap allowlist entries: {stale}"

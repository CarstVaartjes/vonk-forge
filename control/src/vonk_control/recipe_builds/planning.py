"""Recipe builds: planning concerns."""

from __future__ import annotations

import copy
import uuid
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from vonk_forge_contracts import PrebuiltImage

from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.outcome import SecurityRefusalError, UnknownOutcomeError
from vonk_agent_protocol.reason_codes.recipes import RecipeBuildCode
from vonk_control.catalog.revision_contract import RecipeRevisionProjection
from vonk_control.fleet_profiles.persistence import pending_profile_load_for_node
from vonk_control.fleet_profiles.read_observation import observe_selection
from vonk_control.gpu.health import gpu_health_reason
from vonk_control.inventory.items import runtime_value
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.fleet import AgentNode
from vonk_control.prebuilt_images import PREBUILT_NOT_PINNED
from vonk_control.recipe_builds.common import (
    _BUILD_OBSERVATION_DELAYS,
    _LOGGER,
    BUILD_ARTIFACT_FORMAT,
    PREBUILT_USED,
    PrebuiltDecision,
    RecipeBuildError,
    RecipeBuildPlan,
    RecipeBuildResolution,
    RecipeBuildUnknown,
    _available_build_memory,
    _build_disk_envelope,
    _build_disk_reserve,
    _canonical_build,
    _canonical_build_resources,
    _canonical_recipe_document,
    _declared_image_bytes,
    _digest,
    _public_build_network,
    _read_recipe_projection,
    _resolved_adapter,
    _source_bundle_handle,
    _source_policy_document,
    _validate_builder,
    derive_build_input_identity,
)
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    build_plan_document,
    build_policy_document,
)
from vonk_control.reservations.disk import outstanding_disk_reservation_bytes
from vonk_control.source_policy import (
    dockerfile_base_images,
    inspect_build_source_policy,
)
from vonk_control.spark_disk import spark_free_bytes

if TYPE_CHECKING:
    from vonk_control.recipe_builds.service import RecipeBuildService


def _admit_spark_build(
    self: RecipeBuildService,
    builder_node_id: str,
    *,
    now: datetime,
    public_network: bool,
    memory_bytes: int,
    disk_envelope: int,
    profile_application_id: str | None = None,
) -> None:
    """Admit a Spark build against fresh inventory, disk and memory."""
    try:
        snapshot = self._inventory.latest(
            builder_node_id, now=now, maximum_age=self._inventory_max_age
        )
    except KeyError as error:
        raise RecipeBuildUnknown(
            RecipeBuildCode.INVENTORY_MISSING,
            "fresh builder inventory is unavailable",
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        ) from error
    health_reason = gpu_health_reason(snapshot.gpu_health)
    if health_reason is not None:
        raise RecipeBuildUnknown(*health_reason)
    if snapshot.stale:
        raise RecipeBuildUnknown(
            RecipeBuildCode.INVENTORY_STALE,
            "builder inventory is stale",
            reason=WaitReason.STALE_PLAN,
        )
    if "recipe.build.v1" not in snapshot.capabilities:
        raise RecipeBuildUnknown(
            RecipeBuildCode.CAPABILITY_MISSING,
            "builder does not support typed recipe builds",
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
    if public_network and "recipe.build.egress-proxy.v1" not in snapshot.capabilities:
        raise RecipeBuildUnknown(
            RecipeBuildCode.NETWORK_CAPABILITY_MISSING,
            "fresh builder inventory does not prove the hostname-aware build egress boundary",
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )
    with self._sessions() as session:
        if profile_application_id is None:
            pending_load = pending_profile_load_for_node(session, builder_node_id)
            if pending_load is not None:
                # Request-led priority: a background or prefetch build yields
                # the Spark to a pending profile load that needs it, and
                # reports the wait as a retryable capacity decision. Foreground
                # profile-load builds carry their application id and never
                # defer to another load.
                raise RecipeBuildUnknown(
                    RecipeBuildCode.CAPACITY_BUSY,
                    f"builder {builder_node_id} is needed by pending profile load "
                    f"{pending_load}",
                    reason=WaitReason.DEPENDENCY_PENDING,
                )
        disk_reserved = outstanding_disk_reservation_bytes(
            session, builder_node_id, inventory_observed_at=snapshot.received_at
        )
        memory_available = _available_build_memory(session, snapshot)
    # Preserve a separate host reserve so an admitted build cannot crowd
    # out the Spark itself.
    disk_needed = disk_envelope + _build_disk_reserve(snapshot.disk_total_bytes)
    free = spark_free_bytes(
        snapshot.disk_free_bytes,
        snapshot.unused_model_bytes,
        snapshot.unused_compile_cache_bytes,
    )
    if free - disk_reserved < disk_needed:
        if self._spark_space is not None:
            self._spark_space(
                builder_node_id,
                disk_reserved + disk_needed - free,
                source="build",
                subject=builder_node_id,
                reason=RecipeBuildCode.INSUFFICIENT_DISK,
            )
        raise RecipeBuildUnknown(
            RecipeBuildCode.INSUFFICIENT_DISK,
            "builder lacks temporary disk capacity",
        )
    if memory_available < memory_bytes:
        raise RecipeBuildUnknown(
            RecipeBuildCode.INSUFFICIENT_MEMORY,
            "builder lacks build memory capacity",
        )


def _usable_prebuilt(
    recipe_revision_id: str, projected: RecipeRevisionProjection
) -> tuple[PrebuiltImage | None, PrebuiltDecision]:
    """Use the image the signed catalog pins for this revision's content.

    The pin is recorded per exact content digest at catalog sync, so it names
    the image recipes CI built and published for these recipe bytes. Its
    ``build_key`` is the recipes CI's own handle and is never read here: the
    manifest digest is the identity, whatever key derivation produced it.
    Historical pull failures belong to their request; a new request observes
    the same pinned digest again.
    """
    image = projected.prebuilt_image
    if image is None:
        decision = PrebuiltDecision(
            PREBUILT_NOT_PINNED,
            "the signed catalog pins no prebuilt image for this revision",
        )
        _LOGGER.info("recipe revision %s: %s", recipe_revision_id, decision)
        return None, decision
    decision = PrebuiltDecision(
        PREBUILT_USED, f"pulling the catalog's prebuilt image {image.reference}"
    )
    _LOGGER.info("recipe revision %s: %s", recipe_revision_id, decision)
    return image, decision


def prepare_plan(
    self: RecipeBuildService,
    recipe_revision_id: str,
    builder_node_id: str,
    *,
    now: datetime,
    resolution: RecipeBuildResolution | None = None,
    profile_application_id: str | None = None,
) -> RecipeBuildPlan:
    """Re-observe with the bounded, resource-free policy in ``check_source``."""
    last_error: UnknownOutcomeError | None = None
    for delay in _BUILD_OBSERVATION_DELAYS:
        if delay:
            self._sleep(delay)
        try:
            return self._prepare_plan_once(
                recipe_revision_id,
                builder_node_id,
                now=now,
                resolution=resolution,
                profile_application_id=profile_application_id,
            )
        except UnknownOutcomeError as error:
            last_error = error
    assert last_error is not None
    raise last_error


def _prepare_plan_once(
    self: RecipeBuildService,
    recipe_revision_id: str,
    builder_node_id: str,
    *,
    now: datetime,
    resolution: RecipeBuildResolution | None = None,
    profile_application_id: str | None = None,
) -> RecipeBuildPlan:
    with self._sessions() as session:
        revision = session.get(CatalogDocumentRevision, recipe_revision_id)
        if revision is None:
            raise RecipeBuildUnknown(
                RecipeBuildCode.RECIPE_UNRESOLVED,
                "exact recipe authority is unavailable",
            )
        if revision.kind != "recipe" or revision.state != "active":
            raise RecipeBuildUnknown(
                RecipeBuildCode.RECIPE_UNRESOLVED,
                "only a resolved recipe can be built",
            )
        projected = _read_recipe_projection(revision)
        document = _canonical_recipe_document(revision.document)
        build = _canonical_build(document, projected)
        adapter = _resolved_adapter(projected)
        source_sha256 = _source_bundle_handle(revision)
        public_network = _public_build_network(build)
    bundle = self._verified_bundle(build, source_sha256)
    # Inspection is diagnostic. Acceptance of declarative build policy belongs
    # to the kit compiler; managed source bytes are verified at ingress.
    policy = inspect_build_source_policy(
        _source_policy_document(document, build, source_sha256), bundle
    )
    dockerfile_path = build.get("dockerfile") if isinstance(build, dict) else None
    dockerfile_payload = (
        bundle.files.get(dockerfile_path) if isinstance(dockerfile_path, str) else None
    )
    if dockerfile_payload is None:
        raise RecipeBuildUnknown(
            RecipeBuildCode.SOURCE_INVALID,
            "recipe Dockerfile authority is unavailable",
        )
    try:
        base_images = list(dockerfile_base_images(dockerfile_payload))
    except ValueError as error:
        raise RecipeBuildUnknown(
            RecipeBuildCode.SOURCE_UNAVAILABLE,
            "exact Dockerfile base authorities are unavailable",
        ) from error
    prebuilt, prebuilt_decision = self._usable_prebuilt(revision.id, projected)
    if prebuilt is not None:
        builder_binary_digest = prebuilt.digest.removeprefix("sha256:")
        # The persisted receipt has an enrollment foreign key, but this pull
        # has no Spark effect. Recover a missing nominal owner from enrolled
        # bookkeeping without requiring a live/compatible runtime or capacity.
        with self._sessions() as session:
            if session.get(AgentNode, builder_node_id) is None:
                nominal_owner = session.scalar(
                    select(AgentNode.node_id).order_by(AgentNode.node_id).limit(1)
                )
                if nominal_owner is None:
                    raise RecipeBuildUnknown(
                        RecipeBuildCode.NODE_UNKNOWN,
                        "nominal build owner projection is unavailable",
                    )
                builder_node_id = nominal_owner
    else:
        with self._sessions() as session:
            node = session.get(AgentNode, builder_node_id)
            if node is None:
                raise RecipeBuildUnknown(
                    RecipeBuildCode.NODE_UNKNOWN,
                    "builder GPU node is unknown",
                    reason=WaitReason.OBSERVATION_UNAVAILABLE,
                )
            _validate_builder(node)
            assert (
                runtime_value(node, lambda identity: identity.binary_digest) is not None
            )
            builder_binary_digest = runtime_value(
                node, lambda identity: identity.binary_digest
            )
    resources, security = _canonical_build_resources(projected)
    temporary_bytes = resources.temporary_bytes
    memory_bytes = resources.memory_bytes
    cpu_cores = resources.cpu_cores
    processes = resources.processes
    capabilities = list(security.capabilities)
    output_bytes = _declared_image_bytes(document)
    base_image_storage_bytes = resources.download_bytes if base_images else 0
    if prebuilt is None:
        try:
            self._admit_spark_build(
                builder_node_id,
                now=now,
                public_network=public_network,
                memory_bytes=memory_bytes,
                # The rootless builder retains inputs while exporting the
                # image. Treat recipe storage as a generous peak envelope,
                # not an exact quota over Podman's implementation-specific
                # graph.
                disk_envelope=_build_disk_envelope(
                    base_image_bytes=base_image_storage_bytes,
                    temporary_bytes=temporary_bytes,
                    source_bytes=len(bundle.archive),
                    output_bytes=output_bytes,
                ),
                profile_application_id=profile_application_id,
            )
        except RecipeBuildUnknown as error:
            error.prebuilt_unused = (
                None if prebuilt_decision.used else prebuilt_decision
            )
            raise
    model_inputs = projected.build_model_artifacts
    build_identity = derive_build_input_identity(
        build,
        source_bundle_sha256=source_sha256,
        builder_binary_digest=builder_binary_digest,
        artifact_format=BUILD_ARTIFACT_FORMAT,
        base_images=base_images,
        effective_settings=document["settings"],
        model_artifacts=(
            model_inputs
            if isinstance(model_inputs, Sequence)
            and not isinstance(model_inputs, (str, bytes))
            else None
        ),
        runtime_adapter=adapter.document(),
    )
    build_input_sha256 = _digest(build_identity)
    if resolution is not None:
        intent = copy.deepcopy(build_identity)
        intent.pop("builder_binary_digest", None)
        if (
            resolution.recipe_content_sha256 != revision.content_digest
            or resolution.source_bundle_sha256 != source_sha256
            or resolution.input_intent_sha256 != _digest(intent)
        ):
            raise RecipeBuildUnknown(
                RecipeBuildCode.RESOLUTION_STALE,
                "immutable build resolution no longer matches the recipe",
            )
    proposed_build_id = str(uuid.uuid4())
    limits = {
        "cpu_cores": cpu_cores,
        "memory_bytes": memory_bytes,
        "temporary_bytes": temporary_bytes,
        "processes": processes,
        "timeout_seconds": resources.timeout_seconds,
        "output_bytes": output_bytes,
    }
    payload: dict[str, object] = {
        "adapter": adapter.to_wire().model_dump(mode="json"),
        "build_id": proposed_build_id,
        "recipe_revision_id": revision.id,
        "recipe_content_sha256": revision.content_digest,
        "source_bundle_sha256": source_sha256,
        "source_bundle_bytes": len(bundle.archive),
        "build_input_sha256": build_input_sha256,
        "base_images": copy.deepcopy(base_images),
        "base_image_storage_bytes": base_image_storage_bytes,
        "capabilities": capabilities,
        "dockerfile": build["dockerfile"],
        "network": copy.deepcopy(build["network"]),
        "options": (
            projected.build_options.model_dump(mode="json")
            if projected.build_options is not None
            else {}
        ),
        "limits": limits,
    }
    policy_document = {
        "passed": policy.passed,
        "source_bundle_sha256": policy.source_bundle_sha256,
        "dockerfile": policy.dockerfile,
        "findings": [asdict(item) for item in policy.findings],
        "builder_binary_digest": builder_binary_digest,
        "artifact_format": BUILD_ARTIFACT_FORMAT,
    }
    policy_document["prebuilt_decision"] = {
        "code": prebuilt_decision.code,
        "detail": prebuilt_decision.detail,
    }
    if prebuilt is not None:
        policy_document["prebuilt_image"] = prebuilt.reference
    try:
        # Persist the canonical JSON-mode representation.  This is also
        # the representation handed to the agent build queue.
        payload = build_plan_document(payload)
        policy_document = build_policy_document(policy_document)
    except RecipeExecutionContractError as error:
        raise RecipeBuildUnknown(
            RecipeBuildCode.CONTRACT_INVALID,
            "source build envelope is invalid",
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        ) from error
    return RecipeBuildPlan(
        build_id=proposed_build_id,
        recipe_revision_id=revision.id,
        recipe_content_sha256=revision.content_digest,
        builder_node_id=builder_node_id,
        source_bundle_sha256=source_sha256,
        build_input_sha256=build_input_sha256,
        agent_payload=payload,
        policy_report=policy_document,
    )


def plan(
    self: RecipeBuildService,
    recipe_revision_id: str,
    builder_node_id: str,
    *,
    now: datetime,
    resolution: RecipeBuildResolution | None = None,
    profile_application_id: str | None = None,
) -> RecipeBuildPlan:
    """Prepare a build outside locks, then persist it in one short transaction."""
    last_error: UnknownOutcomeError | None = None
    for delay in _BUILD_OBSERVATION_DELAYS:
        if delay:
            self._sleep(delay)
        try:
            prepared = self.prepare_plan(
                recipe_revision_id,
                builder_node_id,
                now=now,
                resolution=resolution,
                profile_application_id=profile_application_id,
            )
            with self._sessions.begin() as session:
                return self.persist_plan_in_session(session, prepared, now=now)
        except UnknownOutcomeError as error:
            last_error = error
    assert last_error is not None
    raise last_error


# SQL selects the current receipt for a revision; unlike content-addressed
# storage, that selection must be fresh for every review and acceptance.
@observe_selection
def reusable_build_id(self: RecipeBuildService, recipe_revision_id: str) -> str | None:
    """The succeeded build whose inputs this revision reproduces, whoever built it.

    The executable inputs identify an image, not the revision that first
    produced it, nor the builder binary that happened to build it: the
    same resolution that lets a download reuse a build. It needs no
    capacity and creates or changes nothing.
    """

    try:
        return self.resolve(recipe_revision_id).build_id
    except UnknownOutcomeError:
        raise
    except SecurityRefusalError:
        raise
    except RecipeBuildError, KeyError, TypeError, ValueError:
        return None

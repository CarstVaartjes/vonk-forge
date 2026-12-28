"""Resolution."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import (
    TYPE_CHECKING,
)
from typing import cast as typing_cast

from sqlalchemy import select
from sqlalchemy.orm import Session
from vonk_forge_contracts import ModelDefinition

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_agent_protocol.state_machines import InstallationState
from vonk_control.categorized_errors import BookkeepingUnknown
from vonk_control.cluster_mappings import (
    ClusterMappingError,
    effective_option_choices,
    mapping_option_choices,
)
from vonk_control.content_identity import same_image
from vonk_control.machine_states import rank_installed
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import (
    STOPPABLE_RUN_STATES,
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
)
from vonk_control.models.mapping import ClusterMapping, ClusterMappingNode
from vonk_control.preparation_contract import RuntimeImageIdentity
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    StoredInstallationPlan,
    installation_serves_authorised_ports,
    parse_stored_installation_plan,
)
from vonk_control.recipe_operations.runtime_specs import (
    OPTION_CHOICES_KEY,
    RecipeRuntimeSpecError,
    resolve_recipe_entities,
)
from vonk_control.revision_images import (
    installed_runtime_image,
    revision_source_bundle,
)
from vonk_control.run_switch_contract.evidence import MappingSelection, RunSwitchReason
from vonk_control.run_switch_contract.requests import SparkGroup, SparkGroupNode
from vonk_control.run_switch_operations.planning_helpers import _as_reason
from vonk_control.stored.states import ClusterMappingState, RecipeBuildState

if TYPE_CHECKING:
    from vonk_control.run_switch_operations.service import RunSwitchOperationService


def _has_live_run(session: Session, installation_id: str) -> bool:
    """Whether this installation still has a run the platform can act on."""
    return (
        session.scalar(
            select(RecipeRun.id)
            .where(
                RecipeRun.installation_id == installation_id,
                RecipeRun.state.in_(STOPPABLE_RUN_STATES),
            )
            .limit(1)
        )
        is not None
    )


class ResolutionMixin:
    def _resolve_documents(
        self,
        session: Session,
        revision: CatalogDocumentRevision | None,
        model_digest: str | None,
        *,
        requested_recipe_digest: str | None,
    ) -> tuple[
        ModelDefinition | None,
        Mapping[tuple[str, str, str], ModelDefinition],
        list[RunSwitchReason],
    ]:
        blockers: list[RunSwitchReason] = []
        model_document: ModelDefinition | None = None
        model_documents: dict[tuple[str, str, str], ModelDefinition] = {}
        if revision is None:
            return None, {}, blockers
        if (
            requested_recipe_digest is not None
            and revision.content_digest != requested_recipe_digest
        ):
            blockers.append(
                _as_reason(
                    RunSwitchCode.RECIPE_DIGEST_CHANGED,
                    "The selected recipe revision digest changed before planning.",
                    scope="recipe",
                    stale=True,
                )
            )
        try:
            resolved = resolve_recipe_entities(session, revision)
            resolved_model_items = resolved.model_revisions
            resolved_model = resolved_model_items[0] if resolved_model_items else None
            resolved_models = resolved.models
            for resolved_item in resolved_model_items:
                candidate_item = resolved_models.get(resolved_item.content_digest)
                if candidate_item is not None:
                    model_documents[
                        (
                            resolved_item.publisher,
                            resolved_item.slug,
                            resolved_item.content_digest,
                        )
                    ] = candidate_item
            model_document = (
                resolved_models.get(resolved_model.content_digest)
                if resolved_model is not None
                else None
            )
            if (
                model_digest is None
                or resolved_model is None
                or resolved_model.content_digest != model_digest
            ):
                blockers.append(
                    _as_reason(
                        RunSwitchCode.MODEL_REVISION_UNAVAILABLE,
                        "The exact model definition selected for this run is not resolved in local catalog authority.",
                        scope="model",
                    )
                )
        except RecipeRuntimeSpecError, RuntimeError, TypeError, ValueError:
            blockers.append(
                _as_reason(
                    RunSwitchCode.RECIPE_DEPENDENCIES_UNAVAILABLE,
                    "Exact model and runtime dependencies could not be resolved from immutable catalog authority.",
                    scope="recipe",
                )
            )
        return model_document, model_documents, blockers

    def _resolve_mapping(
        self,
        session: Session,
        revision: CatalogDocumentRevision,
        group: SparkGroup,
        *,
        actor: str,
        option_choices: Mapping[str, str],
    ) -> tuple[
        ClusterMapping | None,
        MappingSelection | None,
        list[RunSwitchReason],
    ]:
        service = typing_cast("RunSwitchOperationService", self)
        try:
            wanted_choices = effective_option_choices(revision.document, option_choices)
        except ClusterMappingError as error:
            return (
                None,
                None,
                [
                    _as_reason(
                        RunSwitchCode.OPTION_INVALID,
                        str(error),
                        scope="mapping",
                    )
                ],
            )
        desired = tuple(
            (node.node_id, node.rank, node.role, node.endpoint_owner)
            for node in group.nodes
        )
        desired_ids = tuple(node.node_id for node in group.nodes)
        mappings = tuple(
            session.scalars(
                select(ClusterMapping)
                .where(
                    ClusterMapping.recipe_revision_id == revision.id,
                    ClusterMapping.state == ClusterMappingState.READY,
                )
                .order_by(ClusterMapping.generation.desc(), ClusterMapping.id)
            )
        )
        for mapping in mappings:
            nodes = tuple(
                session.scalars(
                    select(ClusterMappingNode)
                    .where(ClusterMappingNode.mapping_id == mapping.id)
                    .order_by(ClusterMappingNode.rank)
                )
            )
            actual = tuple(
                (node.node_id, node.rank, node.role, node.endpoint_owner)
                for node in nodes
            )
            if actual != desired:
                continue
            # A different choice of recipe options is a different mapping (and
            # so a new installation and run) over the same cached model and image.
            if mapping_option_choices(mapping.parameters) != wanted_choices:
                continue
            return mapping, service._mapping_selection(mapping, nodes), []
        try:
            plan = service._mappings.preview(
                revision.id,
                desired_ids,
                {OPTION_CHOICES_KEY: wanted_choices} if wanted_choices else {},
                actor,
            )
        except (
            ClusterMappingError,
            KeyError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as error:
            return (
                None,
                None,
                [
                    _as_reason(
                        RunSwitchCode.MAPPING_INVALID,
                        f"The selected Spark group cannot satisfy the exact recipe topology: {error}",
                        scope="mapping",
                        node_ids=desired_ids,
                    )
                ],
            )
        planned = tuple(
            (node.node_id, node.rank, node.role, node.endpoint_owner)
            for node in plan.nodes
        )
        if planned != desired:
            return (
                None,
                None,
                [
                    _as_reason(
                        RunSwitchCode.MAPPING_GROUP_MISMATCH,
                        "The selected Spark ranks and roles do not form the complete topology required by the recipe.",
                        scope="group",
                        node_ids=desired_ids,
                    )
                ],
            )
        return (
            None,
            MappingSelection(
                mapping_id=None,
                mapping_generation=plan.generation,
                topology_name=plan.topology_name,
                parameters=dict(plan.parameters),
                option_choices=mapping_option_choices(plan.parameters),
                placement_digest=plan.placement_digest,
                action="create",
                nodes=[
                    SparkGroupNode(
                        node_id=node.node_id,
                        rank=node.rank,
                        role=node.role,
                        endpoint_owner=node.endpoint_owner,
                    )
                    for node in plan.nodes
                ],
            ),
            [],
        )

    def _matching_installation(
        self,
        session: Session,
        revision_id: str,
        model_digest: str,
        mapping: ClusterMapping | None,
        group: SparkGroup,
    ) -> RecipeInstallation | None:
        if mapping is None:
            return None
        candidates = tuple(
            session.scalars(
                select(RecipeInstallation)
                .where(
                    RecipeInstallation.recipe_revision_id == revision_id,
                    RecipeInstallation.mapping_id == mapping.id,
                    RecipeInstallation.mapping_generation == mapping.generation,
                    RecipeInstallation.model_content_sha256 == model_digest,
                    RecipeInstallation.state.in_(
                        (
                            InstallationState.INSTALLED,
                            InstallationState.INSTALLING,
                            InstallationState.PARTIAL,
                        )
                    ),
                )
                .order_by(
                    RecipeInstallation.state.desc(),
                    RecipeInstallation.updated_at.desc(),
                )
            )
        )
        desired = {(node.node_id, node.rank, node.role) for node in group.nodes}
        for installation in candidates:
            if not installation_serves_authorised_ports(installation):
                continue
            try:
                parse_stored_installation_plan(installation.plan)
            except RecipeExecutionContractError:
                if not _has_live_run(session, installation.id):
                    # A stopped workload whose stored plan cannot be read is
                    # not installed: prepare a fresh readable installation.
                    continue
            installed = {
                (node.node_id, node.rank, node.role)
                for node in session.scalars(
                    select(InstallationNode).where(
                        InstallationNode.installation_id == installation.id
                    )
                )
                if rank_installed(node.state)
            }
            if installed == desired:
                return installation
        return None

    def _build_is_available(self, candidate: RecipeBuild) -> bool:
        """Whether the recorded receipt still proves a present prepared image."""
        service = typing_cast("RunSwitchOperationService", self)

        if (
            candidate.state != LifecycleState.SUCCEEDED.value
            or candidate.image_digest is None
            or candidate.oci_layout_sha256 is None
            or type(candidate.image_bytes) is not int
        ):
            return False
        return (
            service._build_archive_available is None
            or service._build_archive_available(
                candidate.oci_layout_sha256, candidate.image_bytes
            )
        )

    def _reusable_build(self, session: Session, revision_id: str) -> RecipeBuild | None:
        """The build that resolution reproduces for this revision.

        ``resolve()`` skips builds whose archive is absent, so it names nothing
        once the NAS image expired; callers fall back to the build rows.
        """
        service = typing_cast("RunSwitchOperationService", self)
        reusable_build_id = getattr(service._lifecycle, "reusable_build_id", None)
        try:
            found_id = (
                reusable_build_id(revision_id) if callable(reusable_build_id) else None
            )
        except BookkeepingUnknown:
            # A pending read is not evidence for selecting another receipt.
            raise
        except UnknownOutcomeError:
            found_id = None
        return session.get(RecipeBuild, found_id) if found_id else None

    def _current_builds(
        self, session: Session, revision_id: str
    ) -> Iterator[RecipeBuild]:
        """The builds that may be this recipe's current image, best first.

        A fresh review binds the build whose executable inputs the current
        recipe and source bundle reproduce, whichever revision built it: the
        one build resolution that image preparation also reuses. A newer row
        of this revision that the current inputs no longer reproduce is
        another image, and preparation would refuse the load bound to it.
        Without a reusable build (or while resolution is unobservable),
        preparation names no build to compare, so the current completed image
        of this revision stays the binding. A republished package keeps the
        revision but replaces its source bundle: a build of the earlier
        bundle is another image.
        """
        found = self._reusable_build(session, revision_id)
        if found is not None:
            yield found
        revision = session.get(CatalogDocumentRevision, revision_id)
        yield from session.scalars(
            self._succeeded_builds(
                revision_id,
                revision_source_bundle(revision) if revision is not None else None,
            )
        )

    @staticmethod
    def _succeeded_builds(revision_id: str, source: str | None):
        """Newest first: the SUCCEEDED builds of this revision and source bundle."""
        query = select(RecipeBuild).where(
            RecipeBuild.recipe_revision_id == revision_id,
            RecipeBuild.state == RecipeBuildState.SUCCEEDED.value,
            RecipeBuild.image_digest.is_not(None),
            RecipeBuild.image_bytes.is_not(None),
        )
        if source is not None:
            query = query.where(RecipeBuild.source_bundle_sha256 == source)
        return query.order_by(RecipeBuild.updated_at.desc(), RecipeBuild.id.desc())

    def _installed_image(
        self,
        session: Session,
        installation: RecipeInstallation,
        plan: StoredInstallationPlan,
        revision: CatalogDocumentRevision,
        *,
        expected_image: RuntimeImageIdentity | None,
    ) -> RuntimeImageIdentity | None:
        """The image an installed installation runs, when this load needs it.

        The image is its content: the installed image decides.  A build row or
        a NAS archive only records where the image came from and may be gone
        or replaced without changing what is installed on the Sparks.  What the
        load needs is the accepted image, else the newest SUCCEEDED build row
        of this revision and source bundle (one indexed row; resolve() and the
        NAS archive are never asked).
        """
        if installation.state != InstallationState.INSTALLED:
            return None
        installed = installed_runtime_image(installation, plan)
        if installed is None:
            return None
        if expected_image is not None:
            return installed if same_image(expected_image, installed) else None
        source = revision_source_bundle(revision)
        recorded = (
            session.get(RecipeBuild, installation.recipe_build_id)
            if installation.recipe_build_id
            else None
        )
        if (
            source is not None
            and recorded is not None
            and recorded.source_bundle_sha256 != source
        ):
            # A republished source bundle builds another image.
            return None
        needed = session.scalars(
            self._succeeded_builds(revision.id, source).limit(1)
        ).first()
        return installed if needed is None or same_image(needed, installed) else None

    def _matching_build(
        self,
        session: Session,
        revision_id: str,
        *,
        expected_image: RuntimeImageIdentity | None,
    ) -> RecipeBuild | None:
        service = typing_cast("RunSwitchOperationService", self)
        if expected_image is not None:
            # The accepted image binds content. Producer rows only provide a
            # receipt and can be replaced without changing that consent.
            candidates = session.scalars(
                select(RecipeBuild)
                .where(
                    RecipeBuild.state == RecipeBuildState.SUCCEEDED.value,
                    RecipeBuild.image_digest == expected_image.image_digest,
                    RecipeBuild.oci_layout_sha256 == expected_image.oci_layout_sha256,
                )
                .order_by(RecipeBuild.updated_at.desc(), RecipeBuild.id.desc())
            )
            for candidate in candidates:
                if same_image(
                    candidate, expected_image
                ) and service._build_is_available(candidate):
                    return candidate
            return None

        # A fresh review binds the build whose executable inputs the current
        # recipe and source bundle reproduce, whichever revision built it: the
        # one build resolution that image preparation also reuses. A newer row
        # of this revision that the current inputs no longer reproduce is
        # another image, and preparation would refuse the load bound to it.
        for candidate in self._current_builds(session, revision_id):
            if service._build_is_available(candidate):
                return candidate
        return None

    @staticmethod
    def _latest_build(session: Session, revision_id: str) -> RecipeBuild | None:
        return session.scalar(
            select(RecipeBuild)
            .where(RecipeBuild.recipe_revision_id == revision_id)
            .order_by(RecipeBuild.updated_at.desc(), RecipeBuild.id)
            .limit(1)
        )

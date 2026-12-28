"""Assignment persistence for Fleet profiles."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import TYPE_CHECKING
from typing import cast as _typing_cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import RunSwitchReasonScopeName
from vonk_agent_protocol.state_machines import DesiredAssignmentState
from vonk_control.artifact_jobs.lifecycle import (
    ArtifactIdentity,
    ArtifactLifecycleError,
    require_reference_open,
)
from vonk_control.artifact_reference_scan.model_sets import require_model_sets_open
from vonk_control.catalog.revision_contract import (
    CatalogRevisionContractError,
    RecipeRevisionProjection,
    read_shared_catalog_document,
)
from vonk_control.fleet_profile_contract.alias_suggestion import (
    suggest_assignment_alias,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileAssignmentInput
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.fleet_profiles.contracts import FleetProfileAdmissionEffectBusy
from vonk_control.fleet_profiles.external_alias import refuse_external_aliases
from vonk_control.fleet_profiles.projection_support import _effective_option_choices
from vonk_control.lifecycle.evidence import Residue
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.gateway import GatewayExternalDeployment

if TYPE_CHECKING:
    from vonk_control.fleet_profiles.service import FleetProfileService
    from vonk_control.fleet_profiles.service import (
        FleetProfileService as _FleetProfileService,
    )


def _unreadable_models(session: Session, contents: Collection[str]) -> list[str]:
    """Name each model revision a load of these contents cannot read."""

    notes: list[str] = []
    for revision in session.scalars(
        select(CatalogDocumentRevision)
        .where(
            CatalogDocumentRevision.kind == RunSwitchReasonScopeName.MODEL,
            CatalogDocumentRevision.content_digest.in_(sorted(contents)),
        )
        .order_by(CatalogDocumentRevision.id)
    ):
        try:
            read_shared_catalog_document(revision)
        except CatalogRevisionContractError:
            notes.append(
                f"model {revision.publisher}/{revision.slug}: "
                f"revision {revision.id} is unreadable"
            )
    return notes


class FleetProfileService:
    def _validated_assignments(
        self,
        session: Session,
        values: Sequence[FleetProfileAssignmentInput],
    ) -> tuple[list[FleetProfileAssignmentInput], list[str]]:
        """Canonical assignments to store, and what saving replaced.

        A profile re-submits every assignment on each edit, so a choice the
        recipe stopped offering (a refreshed revision removed or renamed it)
        must not block saving the profile. It is replaced by the recipe
        default, and the notes name each replacement for the caller to show.
        """
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface

        # A name an external model serves is not for a profile to claim; apply
        # also refuses it; this refuses the draft early.
        refuse_external_aliases(
            session,
            {item.assignment_name for item in values if item.assignment_name},
        )
        self._prefetch_recipe_documents(session, values)
        assignments: list[FleetProfileAssignmentInput] = []
        notes: list[str] = []
        models: set[str] = set()
        projections: dict[str, RecipeRevisionProjection] = {}
        taken_aliases = {
            item.assignment_name for item in values if item.assignment_name
        }
        if any(
            item.assignment_name is None
            and item.desired_state == DesiredAssignmentState.RUNNING
            for item in values
        ):
            taken_aliases.update(
                session.scalars(select(GatewayExternalDeployment.alias))
            )
        for value in values:
            resolved = self._recipe_document(session, value.recipe_selector)
            if isinstance(resolved, Residue):
                # A well-formed selector already resolved to catalog identity.
                # Missing active bytes are local evidence, not malformed input.
                assignments.append(value)
                notes.append(
                    f"{value.recipe_selector}: catalog evidence is unavailable"
                )
                continue
            document, revision = resolved
            try:
                if value.recipe_selector not in projections:
                    projections[value.recipe_selector] = self._recipe_projection(
                        session, revision
                    )
                definition = projections[value.recipe_selector]
            except ValueError:
                # Keep authoring intent while the catalog owner repairs evidence.
                assignments.append(value)
                notes.append(
                    f"{value.recipe_selector}: revision {revision.id} is unreadable"
                )
                continue
            models.update(model.content_sha256 for model in definition.models)
            # Every option is saved with an explicit value: the operator's
            # choice, or the recipe default where none was made or offered.
            choices, replaced = _effective_option_choices(
                definition, value.option_choices
            )
            notes.extend(f"{value.recipe_selector}: {note}" for note in replaced)
            alias = value.assignment_name
            if alias is None and value.desired_state == DesiredAssignmentState.RUNNING:
                mode = None if definition.api is None else definition.api.api.mode
                alias = suggest_assignment_alias(
                    definition.served_capabilities, taken_aliases, mode=mode
                )
                if alias is not None:
                    taken_aliases.add(alias)
            # Save the canonical catalog selector.  This is a logical recipe
            # choice; its active revision is deliberately resolved later.
            updates: dict[str, object] = {
                "recipe_selector": self._recipe_selector(document),
                "option_choices": choices,
            }
            if alias is not None:
                updates["assignment_name"] = alias
            normalized = value.model_copy(update=updates)
            assignments.append(normalized)
        # Saving names a model and needs none of its bytes, so neither a removal nor
        # a damaged model refuses it: a waiting removal sees the profile and ends, a
        # load prepares what a finished one deleted, and the notes name the damage.
        notes.extend(_unreadable_models(session, models))
        return assignments, notes

    @staticmethod
    def _reserve_preview_assets(
        session: Session, preview: FleetProfilePreview, *, now: datetime
    ) -> None:
        """Gate every exact asset before accepting application effects."""

        model_sets = sorted(
            {item.model.artifact_set_sha256 for item in preview.preparation_decisions}
        )
        runtime_images = sorted(
            {
                item.runtime_image.oci_layout_sha256
                for item in preview.preparation_decisions
            }
        )
        try:
            if model_sets:
                require_model_sets_open(session, model_sets, now=now)
            if runtime_images:
                require_reference_open(
                    session,
                    (
                        ArtifactIdentity("runtime-image", digest)
                        for digest in runtime_images
                    ),
                    now=now,
                )
        except ArtifactLifecycleError as error:
            # The artifact owner holds the gate (a removal or an inspection is in
            # progress): admission waits, parked and retried by its owner, and the
            # load is planned again against what is there when the gate opens.
            raise FleetProfileAdmissionEffectBusy(
                f"{error.code}: {error.detail}"
            ) from error

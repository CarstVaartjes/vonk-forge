"""Assignment persistence for Fleet profiles."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING
from typing import cast as _typing_cast

from sqlalchemy.orm import Session

from vonk_control.artifact_jobs.lifecycle import (
    ArtifactIdentity,
    ArtifactLifecycleError,
    require_reference_open,
)
from vonk_control.artifact_reference_scan.model_sets import require_model_sets_open
from vonk_control.catalog.revision_contract import RecipeRevisionProjection
from vonk_control.fleet_profile_contract.definitions import FleetProfileAssignmentInput
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.fleet_profiles.contracts import FleetProfileAdmissionEffectBusy
from vonk_control.fleet_profiles.external_alias import refuse_external_aliases
from vonk_control.fleet_profiles.projection_support import _effective_option_choices
from vonk_control.lifecycle.evidence import Residue

if TYPE_CHECKING:
    from vonk_control.fleet_profiles.service import FleetProfileService
    from vonk_control.fleet_profiles.service import (
        FleetProfileService as _FleetProfileService,
    )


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
        projections: dict[str, RecipeRevisionProjection] = {}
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
            # Every option is saved with an explicit value: the operator's
            # choice, or the recipe default where none was made or offered.
            choices, replaced = _effective_option_choices(
                definition, value.option_choices
            )
            notes.extend(f"{value.recipe_selector}: {note}" for note in replaced)
            # Save the canonical catalog selector.  This is a logical recipe
            # choice; its active revision is deliberately resolved later.
            normalized = value.model_copy(
                update={
                    "recipe_selector": self._recipe_selector(document),
                    "option_choices": choices,
                }
            )
            assignments.append(normalized)
        # Saving names a model and needs none of its bytes, so no removal refuses
        # it: a waiting removal sees the profile and ends, and a load prepares
        # what a finished one deleted.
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

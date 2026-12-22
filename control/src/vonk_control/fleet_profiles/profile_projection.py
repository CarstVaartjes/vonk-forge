"""Profile projection for Fleet profiles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import cast as _typing_cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import (
    ProfileDocumentState,
    RunSwitchReasonScopeName,
)
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheBlockerCode
from vonk_agent_protocol.state_machines import AssetAvailability
from vonk_control.catalog.revision_contract import RecipeRevisionProjection
from vonk_control.fleet_profile_contract.definitions import (
    FleetAssignmentModelView,
    FleetAssignmentRecipeView,
    FleetCacheSummary,
    FleetNodeView,
    FleetProfileAssignment,
    FleetProfileAssignmentInput,
    FleetProfileAssignmentView,
    FleetProfileDefinition,
    FleetProfileView,
    profile_load_due,
)
from vonk_control.fleet_profiles.assignment_assessment import (
    _assignment_rows,
    _assignment_state,
    _AssignmentRows,
)
from vonk_control.fleet_profiles.contracts import _SelectedProfileSnapshot
from vonk_control.fleet_profiles.dependencies import (
    _INSTALLATION_POLICY_ADAPTER,
    _LOGGER,
    _OBSERVED_ASSIGNMENT_LABELS,
)
from vonk_control.fleet_profiles.projection_support import (
    _aware,
    _digest,
    _effective_option_choices,
    _profile_document,
)
from vonk_control.fleet_profiles.saved_profiles import _definition
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    retire_as_unknown,
)
from vonk_control.model_cache.contract import CachedResourceEstimate
from vonk_control.models.catalog import CatalogDocument, CatalogDocumentRevision
from vonk_control.models.fleet import AgentNode, AgentNodeProfile, FleetProfile
from vonk_control.recipe_update_batches.notice import (
    RecipeUpdateNotice,
    recipe_update_notice,
)
from vonk_control.stored.states import CatalogRevisionState

if TYPE_CHECKING:
    from vonk_control.fleet_profiles.service import FleetProfileService
    from vonk_control.fleet_profiles.service import (
        FleetProfileService as _FleetProfileService,
    )


@dataclass(frozen=True)
class _ProfilePageReads:
    """What every profile on one read shares, read once rather than per row."""

    selection: _SelectedProfileSnapshot | Residue | None
    # Unrevoked Sparks in node order, with the name to show for each.
    roster: tuple[tuple[str, str], ...]
    model_titles: dict[tuple[str, str, str], str | None]


class FleetProfileService:
    def _page_reads(
        self, session: Session, choices: Sequence[FleetProfileAssignmentInput]
    ) -> _ProfilePageReads:
        """Read the selection, roster, recipe heads and model titles in set queries."""
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        self._prefetch_recipe_documents(session, choices)
        node_ids = tuple(
            session.scalars(
                select(AgentNode.node_id)
                .where(AgentNode.revoked_at.is_(None))
                .order_by(AgentNode.node_id)
            )
        )
        display_names = dict(
            session.execute(
                select(AgentNodeProfile.node_id, AgentNodeProfile.display_name).where(
                    AgentNodeProfile.node_id.in_(node_ids)
                )
            ).all()
        )
        return _ProfilePageReads(
            selection=self._selected_profile_snapshot(session),
            roster=tuple(
                (node_id, display_names.get(node_id, node_id)) for node_id in node_ids
            ),
            model_titles=self._model_titles(session, choices),
        )

    def _view(
        self,
        session: Session,
        row: FleetProfile,
        *,
        observe: bool = True,
        page: _ProfilePageReads | None = None,
        profile_definition: FleetProfileDefinition | None = None,
    ) -> FleetProfileView:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        # Saves return the same typed projection with unobserved cache/live
        # fields unknown. Admission and full reads still observe exact assets;
        # a draft edit needs neither filesystem walks nor workload assessment.
        # The saved definition is read once and serves the choices, the
        # document digest and the view.
        if profile_definition is None:
            profile_definition = _definition(row)
        choices = tuple(profile_definition.assignments)
        if page is None:
            page = self._page_reads(session, choices)
        assignments: list[FleetProfileAssignmentView] = []
        cache_cached = 0
        cache_missing = 0
        cache_unknown = 0
        warnings: list[str] = []
        selection = page.selection
        if isinstance(selection, Residue):
            # Preserve draft reads even if the selected receipt is damaged.
            # The application worker owns failing that receipt explicitly.
            selection = None
            warnings.append("The selected profile application is unreadable")
        loaded = (
            selection
            if selection is not None and selection.profile_id == row.id
            else None
        )
        loaded_assignments = loaded.intended.assignments if loaded is not None else None
        assignment_rows = (
            _assignment_rows(session, loaded_assignments)
            if observe and loaded_assignments
            else None
        )
        assigned_nodes = (
            {
                node.node_id
                for assignment in loaded_assignments
                for node in assignment.nodes
            }
            if loaded_assignments is not None
            else {node_id for choice in choices for node_id in choice.spark_ids}
        )
        projections: dict[str, RecipeRevisionProjection] = {}
        head_errors: dict[str, str] = {}
        for selector in dict.fromkeys(choice.recipe_selector for choice in choices):
            head = self._recipe_document(session, selector)
            if isinstance(head, Residue):
                head_errors[selector] = head.note
                continue
            try:
                projections[selector] = self._recipe_projection(session, head[1])
            except ValueError as error:
                head_errors[selector] = str(error)
        model_names = page.model_titles
        resolved_choices = (
            self._resolve_choices(
                session,
                [
                    choice
                    for choice in choices
                    if choice.recipe_selector not in head_errors
                ],
            )
            if observe
            else {}
        )
        for choice in choices:
            resolved_head = self._recipe_document(session, choice.recipe_selector)
            head_error = head_errors.get(choice.recipe_selector)
            if head_error is not None:
                # Show an unreadable head as needing attention; never substitute
                # a different revision or hide the rest of the saved profile.
                _LOGGER.warning(
                    "profile %s choice %s needs attention: %s",
                    row.id,
                    choice.recipe_selector,
                    head_error,
                )
                warnings.append(
                    f"Recipe {choice.recipe_selector} needs attention: "
                    "no current revision is available: the recipe is no longer "
                    "published, or its current revision is unreadable"
                )
                cache_unknown += 1
                assignments.append(
                    self._attention_assignment(
                        session,
                        choice,
                        loaded=loaded,
                        observe=observe,
                        rows=assignment_rows,
                    )
                )
                continue
            assert not isinstance(resolved_head, Residue)
            choice_key = (choice.recipe_selector, choice.model_variant)
            resolved_choice = (
                resolved_choices[choice_key] if observe else (*resolved_head, None)
            )
            if isinstance(resolved_choice, Residue):
                # (Unreachable in practice: the head resolved just above.)
                cache_unknown += 1
                assignments.append(
                    self._attention_assignment(
                        session,
                        choice,
                        loaded=loaded,
                        observe=observe,
                        rows=assignment_rows,
                    )
                )
                continue
            recipe, revision, cache = resolved_choice
            if isinstance(cache, Residue):
                warnings.append(cache.note)
                cache = None
            definition = projections[choice.recipe_selector]
            required = definition.topology.node_count
            if observe and self._cache_resolver is None:
                warnings.append(
                    "Cache resolution is unavailable until the cache service is configured"
                )
            recipe_state = (
                "Cached"
                if cache is not None and cache.recipe.cached
                else "Recipe not cached"
                if cache is not None
                else AssetAvailability.UNKNOWN.value
            )
            if cache is not None and (
                ModelCacheBlockerCode.RECIPE_NOT_CACHED in cache.blockers
            ):
                # The selected exact revision is bound into the profile, so the
                # load prepares this cache entry rather than accept a
                # silently different older revision.
                warnings.append(
                    f"Recipe {recipe.publisher}/{recipe.slug} revision "
                    f"{revision.revision_number} is not in the local cache; "
                    "the Controller prepares the exact cache entry when the profile loads"
                )
            model_state = (
                "Cached"
                if cache is not None and cache.model.cached
                else "Model not cached"
                if cache is not None
                else AssetAvailability.UNKNOWN.value
            )
            if cache is None:
                if observe:
                    warnings.append(
                        "Cache observation is pending or unavailable; retry this profile read."
                    )
                cache_unknown += 1
            elif recipe_state == "Cached" and model_state == "Cached":
                cache_cached += 1
            else:
                cache_missing += 1
            resources = (
                cache.resources if cache is not None else CachedResourceEstimate()
            )
            missing = next(
                (
                    reference
                    for reference in definition.models
                    if model_names[
                        (
                            reference.publisher,
                            reference.slug,
                            reference.content_sha256,
                        )
                    ]
                    is None
                ),
                None,
            )
            if missing is not None:
                unavailable = retire_as_unknown(
                    "profile-model",
                    revision.id,
                    BookkeepingReason.EVIDENCE_UNAVAILABLE,
                    f"exact recipe model {missing.publisher}/{missing.slug}@{missing.content_sha256} is not active",
                )
                warnings.append(unavailable.note)
                assignments.append(
                    self._attention_assignment(
                        session,
                        choice,
                        loaded=loaded,
                        observe=observe,
                        rows=assignment_rows,
                    )
                )
                continue
            primary = definition.models[0]
            model_name = model_names[
                (primary.publisher, primary.slug, primary.content_sha256)
            ]
            model_selector = f"{primary.publisher}/{primary.slug}"
            assignment_selector = self._assignment_selector(choice)
            effective_choices, choice_notes = _effective_option_choices(
                definition, choice.option_choices
            )
            warnings.extend(
                f"{recipe.publisher}/{recipe.slug}: {note}" for note in choice_notes
            )
            recipe_update = self._loaded_recipe_update(
                session, loaded_assignments, recipe, revision, choice.spark_ids
            )
            assignments.append(
                FleetProfileAssignmentView(
                    selector=assignment_selector,
                    display_name=recipe.title,
                    recipe_selector=f"{recipe.publisher}/{recipe.slug}",
                    recipe_id=recipe.id,
                    spark_ids=list(choice.spark_ids),
                    required_sparks=required,
                    assigned_sparks=len(choice.spark_ids),
                    model=FleetAssignmentModelView(
                        selector=model_selector,
                        name=model_name,
                        variant=choice.model_variant,
                        state=model_state,
                        content_sha256=(
                            cache.model.content_sha256 if cache is not None else None
                        ),
                    ),
                    recipe=FleetAssignmentRecipeView(
                        selector=f"{recipe.publisher}/{recipe.slug}",
                        name=recipe.title,
                        state=recipe_state,
                        revision_id=revision.id,
                    ),
                    resources=resources,
                    option_choices=effective_choices,
                    gpu_clock=choice.gpu_clock,
                    observed_state=(
                        self._observed_assignment_state(
                            session,
                            loaded,
                            recipe_id=recipe.id,
                            spark_ids=choice.spark_ids,
                            rows=assignment_rows,
                        )
                        if observe
                        else AssetAvailability.UNKNOWN.value
                    ),
                    recipe_update=recipe_update,
                )
            )
        fleet = [
            FleetNodeView(
                selector=node_id,
                display_name=display_name,
                state="Assigned" if node_id in assigned_nodes else "Idle",
            )
            for node_id, display_name in page.roster
        ]
        document = _profile_document(row, profile_definition)
        loaded_revision = (
            selection.profile_revision
            if selection is not None and selection.profile_id == row.id
            else None
        )
        return FleetProfileView(
            maintenance_wait=selection.wait
            if selection is not None and selection.profile_id == row.id
            else None,
            id=row.id,
            number=row.number,
            revision=row.revision,
            name=row.name,
            description=row.description,
            installation_policy=_INSTALLATION_POLICY_ADAPTER.validate_python(
                row.installation_policy, strict=True
            ),
            labels=dict(row.labels),
            favorite=row.favorite,
            definition=profile_definition,
            assignments=assignments,
            fleet=fleet,
            status=ProfileDocumentState.LOADED.value
            if loaded_revision is not None
            else ProfileDocumentState.SAVED.value,
            loaded_revision=loaded_revision,
            cache_summary=FleetCacheSummary(
                cached=cache_cached, missing=cache_missing, unknown=cache_unknown
            ),
            warnings=sorted(set(warnings)),
            next_actions=[
                f"vonkctl --profile {row.number} "
                + (
                    "profile load"
                    if profile_load_due(
                        saved=row.revision,
                        loaded=loaded_revision,
                        assignments=list(
                            zip(
                                (choice.desired_state for choice in choices),
                                assignments,
                                strict=True,
                            )
                        ),
                    )
                    else "profile endpoint"
                )
            ],
            profile_digest=_digest(document),
            created_by=row.created_by,
            created_at=_aware(row.created_at),
            updated_at=_aware(row.updated_at),
        )

    @staticmethod
    def _loaded_recipe_update(
        session: Session,
        loaded_assignments: Sequence[FleetProfileAssignment] | None,
        recipe: CatalogDocument,
        newest: CatalogDocumentRevision,
        spark_ids: Sequence[str],
    ) -> RecipeUpdateNotice | None:
        """Say when the loaded workload runs an older revision than `newest`.

        Load and run always resolve the newest revision, so this only ever
        describes what is already running; it never restarts anything.
        """

        if loaded_assignments is None:
            return None
        nodes = set(spark_ids)
        loaded = next(
            (
                assignment
                for assignment in loaded_assignments
                if assignment.recipe_id == recipe.id
                and {node.node_id for node in assignment.nodes} == nodes
            ),
            None,
        )
        if loaded is None or loaded.recipe_revision_id == newest.id:
            return None
        running = session.get(CatalogDocumentRevision, loaded.recipe_revision_id)
        if running is None:
            return None
        return recipe_update_notice(recipe.title, running, newest)

    @classmethod
    def _observed_assignment_state(
        cls,
        session: Session,
        loaded: _SelectedProfileSnapshot | None,
        *,
        recipe_id: str,
        spark_ids: Sequence[str],
        rows: _AssignmentRows | None = None,
    ) -> str:
        """Project one saved assignment onto the live loaded application.

        Only the currently selected application's exact assignment says what
        is loaded; a saved edit that application does not contain is honestly
        "Not loaded".  The label comes from the same assignment-state predicate
        that reconciliation and endpoint publication use, with the images the
        application accepted, never a second opinion.
        """
        cls = _typing_cast("type[_FleetProfileService]", cls)  # noqa: PLW0642 -- assembled mixin interface

        if loaded is None:
            return "Not loaded"
        nodes = set(spark_ids)
        assignment = next(
            (
                assignment
                for assignment in loaded.intended.assignments
                if assignment.recipe_id == recipe_id
                and {node.node_id for node in assignment.nodes} == nodes
            ),
            None,
        )
        if assignment is None:
            return "Not loaded"
        return _OBSERVED_ASSIGNMENT_LABELS[
            _assignment_state(
                session,
                assignment,
                expected_image=loaded.plan.accepted_images.get(assignment.id),
                rows=rows,
            ).current_state
        ]

    def _attention_assignment(
        self,
        session: Session,
        choice: FleetProfileAssignmentInput,
        *,
        loaded: _SelectedProfileSnapshot | None,
        observe: bool = True,
        rows: _AssignmentRows | None = None,
    ) -> FleetProfileAssignmentView:
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        document_id = session.scalar(
            select(CatalogDocument.id).where(
                CatalogDocument.kind == "recipe",
                CatalogDocument.publisher == choice.recipe_selector.split("/")[0],
                CatalogDocument.slug == choice.recipe_selector.split("/")[-1],
            )
        )
        return FleetProfileAssignmentView(
            selector=self._assignment_selector(choice),
            display_name=choice.recipe_selector,
            recipe_selector=choice.recipe_selector,
            recipe_id=document_id,
            spark_ids=list(choice.spark_ids),
            assigned_sparks=len(choice.spark_ids),
            model=FleetAssignmentModelView(
                variant=choice.model_variant, state="Needs attention"
            ),
            recipe=FleetAssignmentRecipeView(
                selector=choice.recipe_selector, state="Needs attention"
            ),
            observed_state=(
                self._observed_assignment_state(
                    session,
                    loaded,
                    recipe_id=document_id,
                    spark_ids=choice.spark_ids,
                    rows=rows,
                )
                if observe and document_id is not None
                else AssetAvailability.UNKNOWN.value
                if not observe
                else "Not loaded"
            ),
        )

    def _model_titles(
        self, session: Session, choices: Sequence[FleetProfileAssignmentInput]
    ) -> dict[tuple[str, str, str], str | None]:
        """Resolve exact model titles in one query, without parsing recipes again."""
        self = _typing_cast("_FleetProfileService", self)  # noqa: PLW0642 -- assembled mixin interface
        references = set()
        for selector in dict.fromkeys(choice.recipe_selector for choice in choices):
            head = self._recipe_document(session, selector)
            if isinstance(head, Residue):
                continue
            try:
                definition = self._recipe_projection(session, head[1])
            except ValueError:
                continue
            references.update(
                (item.publisher, item.slug, item.content_sha256)
                for item in definition.models
            )
        if not references:
            return {}
        titles: dict[tuple[str, str, str], str | None] = dict.fromkeys(references)
        for publisher, slug, digest, title in session.execute(
            select(
                CatalogDocumentRevision.publisher,
                CatalogDocumentRevision.slug,
                CatalogDocumentRevision.content_digest,
                CatalogDocument.title,
            )
            .join(
                CatalogDocument,
                CatalogDocument.id == CatalogDocumentRevision.document_id,
            )
            .where(
                CatalogDocumentRevision.kind == RunSwitchReasonScopeName.MODEL,
                CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
                CatalogDocumentRevision.content_digest.in_(
                    [item[2] for item in references]
                ),
            )
        ):
            titles[(publisher, slug, digest)] = title
        return titles

"""Library projection: local state concerns."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, cast

from pydantic import ValidationError
from sqlalchemy import (
    Select,
    String,
    and_,
    column,
    func,
    or_,
    select,
    values,
)
from sqlalchemy.orm import load_only

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.outcome import SecurityRefusalError
from vonk_agent_protocol.state_machines import (
    AssetAvailability,
    InstallationState,
    RunState,
    adopt_machine_state,
)
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.api_availability import AVAILABILITY_ERRORS
from vonk_control.catalog.queries import active_head_revision
from vonk_control.content_identity import recipe_content_membership
from vonk_control.library.assessment import unassessed
from vonk_control.library.contract import (
    LibraryCacheState,
    LibraryLocalProgress,
    LibraryLocalState,
    LibraryRecipeProjection,
)
from vonk_control.library.image_presence import ImageKey, ImagePresence
from vonk_control.library_projection.common import (
    LibraryControllerState,
    _controller_state,
    _note_unreadable,
    compose_recipe_state,
    highest_state,
)
from vonk_control.machine_states import INSTALLATION_ACTIVE
from vonk_control.model_cache import states as model_cache_states
from vonk_control.model_cache.contract import (
    CacheManifest,
    CacheOperationKind,
    ModelCacheOperationProgress,
)
from vonk_control.model_cache.errors import ModelCacheError
from vonk_control.model_cache.lineage import verifies_model
from vonk_control.model_cache.resolution import resolve_recipe_set
from vonk_control.models.cache import ModelCacheOperation, ModelCacheSet, RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.operations.progress import project_progress_for_state
from vonk_control.operator_acceptance.receipt_contract import ReceiptOwner
from vonk_control.revision_images import revision_images
from vonk_control.runs.states import ALL_RUN_STATES, holds_capacity
from vonk_control.stored.rows import read_row_column
from vonk_control.stored.states import CatalogRevisionState, RecipeBuildState
from vonk_control.waits.persisted import read_wait

if TYPE_CHECKING:
    from vonk_control.library_projection.service import LibraryProjection


def _assessed(
    self: LibraryProjection,
    recipes: Sequence[LibraryRecipeProjection],
    *,
    deadline: float,
) -> list[LibraryRecipeProjection]:
    """Assess within what is left of this request's budget."""

    if self._assessment is not None:
        return self._assessment(
            recipes, budget_seconds=max(0.0, deadline - time.monotonic())
        )
    return [
        item.model_copy(
            update={
                "assessment": unassessed(
                    self._clock,
                    "The Controller placement and cache assessment is unavailable.",
                )
            }
        )
        for item in recipes
    ]


# A recipe's artifact set digest is a pure function of its content, so a
# resolved one is remembered for the process; a failure is never remembered.
_RESOLVED_RECIPE_SETS: dict[str, str] = {}
_RESOLVED_RECIPE_SETS_BOUND = 4096


def _recipe_model_digests(self: LibraryProjection) -> dict[str, list[str]]:
    """The model digests each active recipe binds, from the catalog snapshot."""

    _, recipes = self._catalog_snapshot
    return {
        row.content_digest: [reference.content_sha256 for reference in recipe.models]
        for row, recipe in recipes
    }


def _state_digests(self: LibraryProjection, digests: Sequence[str]) -> list[str]:
    """The digests whose evidence decides the state of ``digests``.

    A model's installations, runs and artifact sets are recorded against the
    recipes that bind it, so a model's state reads those recipes too. This is the
    one rule every endpoint asks through, so a digest has the same state in the
    list, the cached list and the detail, whatever else the request named.
    """

    asked = set(digests)
    readers = {
        recipe
        for recipe, models in self._recipe_model_digests().items()
        if asked.intersection(models)
    }
    return sorted(asked | readers)


def _local_state_snapshot(
    self: LibraryProjection,
    digests: Sequence[str],
) -> Mapping[str, LibraryLocalState] | None:
    try:
        candidate = (
            self._local_state()
            if self._local_state is not None
            else self._database_local_state(self._state_digests(digests))
        )
    except SecurityRefusalError:
        raise
    except (*AVAILABILITY_ERRORS, RuntimeError, TypeError, ValueError):
        _note_unreadable("local-state", "provider", "observation is unavailable")
        return None
    snapshot: dict[str, LibraryLocalState] = {}
    for digest in digests:
        raw = candidate.get(digest)
        if raw:
            try:
                snapshot[digest] = (
                    raw
                    if isinstance(raw, LibraryLocalState)
                    else LibraryLocalState.model_validate_json(canonical_message(raw))
                )
            except TypeError, ValueError:
                snapshot[digest] = LibraryLocalState(
                    controller=cast(
                        LibraryControllerState, AssetAvailability.UNKNOWN.value
                    )
                )
    return snapshot


def _local(
    digest: str,
    *,
    kind: str,
    snapshot: Mapping[str, LibraryLocalState] | None,
) -> LibraryLocalState:
    if snapshot is None:
        return LibraryLocalState(
            controller=cast(LibraryControllerState, AssetAvailability.UNKNOWN.value)
        )
    observed = snapshot.get(digest)
    raw = observed.model_dump(mode="json") if observed is not None else {}
    try:
        return LibraryLocalState.model_validate_json(
            canonical_message(raw or {"controller": "not_cached"})
        )
    except TypeError, ValueError:
        _note_unreadable(kind, digest, "local observation is unavailable")
        return LibraryLocalState(
            controller=cast(LibraryControllerState, AssetAvailability.UNKNOWN.value)
        )


def _latest_cache_operations(
    set_members: Sequence[tuple[str, str]],
) -> Select[str]:
    """The latest download or repair request per requested digest.

    ``set_members`` pairs each relevant artifact set with the requested digests
    it serves. The history is matched to them by an equality join on the
    indexed set column, so the cost grows with the requested digests plus the
    retained history, never with their product. UUID is only a deterministic
    tie-break after durable request time.
    """

    if not set_members:
        return select(ModelCacheOperation.id).where(ModelCacheOperation.id.in_(()))
    members = (
        values(
            column("artifact_set_sha256", String),
            column("digest", String),
            name="set_members",
        )
        .data(list(set_members))
        .cte()
    )
    ranked = (
        select(
            ModelCacheOperation.id,
            func.row_number()
            .over(
                partition_by=members.c.digest,
                order_by=(
                    ModelCacheOperation.created_at.desc(),
                    ModelCacheOperation.id.desc(),
                ),
            )
            .label("position"),
        )
        .join(
            members,
            ModelCacheOperation.artifact_set_sha256 == members.c.artifact_set_sha256,
        )
        .where(
            ModelCacheOperation.kind.in_(
                (CacheOperationKind.DOWNLOAD, CacheOperationKind.REPAIR)
            )
        )
        .subquery()
    )
    return select(ranked.c.id).where(ranked.c.position == 1)


def _fold_local_facts(
    cache_facts: Mapping[str, LibraryLocalState],
    asset_facts: Mapping[str, LibraryLocalState],
    *,
    recipe_digests: set[str],
) -> dict[str, LibraryLocalState]:
    """One state per digest from its cache facts and its asset facts.

    A recipe is cached only when its own artifact set (every selected file of
    every bound model) and what was built or installed from it both are: the
    lower state wins and the set's download progress stays attached. A model
    digest, which has no such split, keeps the highest state as before.
    """

    result: dict[str, LibraryLocalState] = {}
    for digest in cache_facts.keys() | asset_facts.keys():
        cache, assets = cache_facts.get(digest), asset_facts.get(digest)
        if cache is None or assets is None:
            result[digest] = cast(LibraryLocalState, cache or assets).model_copy()
        elif digest in recipe_digests:
            result[digest] = compose_recipe_state(cache, assets)
        else:
            result[digest] = highest_state(cache, assets)
    return result


def _database_local_state(
    self: LibraryProjection,
    digests: Sequence[str],
) -> Mapping[str, LibraryLocalState]:
    """Read all controller/cache/Spark-local evidence in one bounded batch.

    This is deliberately a projection query, not a per-document callback.  A
    local revision remains visible even when the active catalog pointer has
    moved on; the immutable catalog row supplies its canonical document.

    Read only the scoped rows and columns the projection uses. Cache manifests
    use the shared row reader so damage cannot discard unrelated local state;
    compiled plans and per-artifact progress are not transferred here.
    """
    if not digests:
        return {}
    requested_digests = set(digests)
    with self._sessions() as session:
        revisions = session.execute(
            select(
                CatalogDocumentRevision.id,
                CatalogDocumentRevision.content_digest,
                and_(
                    CatalogDocumentRevision.state == CatalogRevisionState.ACTIVE,
                    active_head_revision(),
                ),
            ).where(
                CatalogDocumentRevision.kind == ReceiptOwner.RECIPE,
                CatalogDocumentRevision.content_digest.in_(digests),
            )
        ).all()
        # A recipe's cache facts belong to its own artifact set, resolved the way
        # admission resolves it; the recipe that cached the set first is
        # provenance on the row, never the key a reader joins on.
        recipe_sets: dict[str, str] = {}
        unresolved: set[str] = set()
        for revision_id, recipe_digest, _ in revisions:
            if recipe_digest in recipe_sets:
                continue
            known = _RESOLVED_RECIPE_SETS.get(recipe_digest)
            if known is not None:
                recipe_sets[recipe_digest] = known
                continue
            try:
                resolved = resolve_recipe_set(session, revision_id).digest
            except ModelCacheError, TypeError, ValueError:
                # A refusal for one recipe leaves that recipe unknown; it does
                # not fail the page.
                _note_unreadable(
                    "recipe artifact set", recipe_digest, "set is not resolvable"
                )
                unresolved.add(recipe_digest)
            else:
                if len(_RESOLVED_RECIPE_SETS) >= _RESOLVED_RECIPE_SETS_BOUND:
                    _RESOLVED_RECIPE_SETS.pop(next(iter(_RESOLVED_RECIPE_SETS)), None)
                _RESOLVED_RECIPE_SETS[recipe_digest] = resolved
                recipe_sets[recipe_digest] = resolved
        # The shared manifest reader decides exact content membership, so damage
        # in one manifest cannot discard unrelated local state.
        cache_sets = [
            (
                row.artifact_set_sha256,
                row.model_content_sha256,
                row.state,
                read_row_column(row, "manifest"),
            )
            for row in session.scalars(
                select(ModelCacheSet)
                .options(
                    load_only(
                        ModelCacheSet.artifact_set_sha256,
                        ModelCacheSet.model_content_sha256,
                        ModelCacheSet.state,
                        ModelCacheSet.manifest,
                    )
                )
                .where(
                    or_(
                        ModelCacheSet.model_content_sha256.in_(digests),
                        ModelCacheSet.artifact_set_sha256.in_(
                            sorted(set(recipe_sets.values()))
                        ),
                        verifies_model(session, requested_digests),
                    )
                )
            )
        ]
        reference_digests = {
            set_id: {
                reference.content_sha256
                for reference in (
                    manifest.verified_models
                    if isinstance(manifest, CacheManifest)
                    else []
                )
            }
            for set_id, _, _, manifest in cache_sets
        }
        # The recipes whose own artifact set this is.
        own_digests: dict[str, set[str]] = {}
        for recipe_digest, set_id in recipe_sets.items():
            own_digests.setdefault(set_id, set()).add(recipe_digest)
        set_members = sorted(
            (set_id, digest)
            for set_id, model_digest, _, _ in cache_sets
            for digest in requested_digests.intersection(
                (
                    model_digest,
                    *own_digests.get(set_id, ()),
                    *reference_digests[set_id],
                )
            )
        )
        cache_operations = session.scalars(
            select(ModelCacheOperation)
            .options(
                load_only(
                    ModelCacheOperation.id,
                    ModelCacheOperation.state,
                    ModelCacheOperation.artifact_set_sha256,
                    ModelCacheOperation.progress,
                    ModelCacheOperation.wait_evidence,
                    ModelCacheOperation.next_action_at,
                )
            )
            .where(ModelCacheOperation.id.in_(_latest_cache_operations(set_members)))
            .order_by(ModelCacheOperation.created_at, ModelCacheOperation.id)
        ).all()
        # A build of an earlier source bundle, which a republished package leaves
        # behind, is not the recipe's build.
        builds = session.execute(
            select(
                RecipeBuild.recipe_revision_id,
                RecipeBuild.state,
                RecipeBuild.oci_layout_sha256,
                RecipeBuild.image_bytes,
            )
            .join(
                CatalogDocumentRevision,
                CatalogDocumentRevision.id == RecipeBuild.recipe_revision_id,
            )
            .where(
                recipe_content_membership(RecipeBuild.recipe_revision_id, digests),
                or_(
                    CatalogDocumentRevision.source_bundle_sha256.is_(None),
                    CatalogDocumentRevision.source_bundle_sha256
                    == RecipeBuild.source_bundle_sha256,
                ),
            )
        ).all()
        installations = session.execute(
            select(
                RecipeInstallation.id,
                RecipeInstallation.recipe_revision_id,
                RecipeInstallation.state,
                RecipeInstallation.model_content_sha256,
            ).where(
                or_(
                    recipe_content_membership(
                        RecipeInstallation.recipe_revision_id, digests
                    ),
                    RecipeInstallation.model_content_sha256.in_(digests),
                )
            )
        ).all()
        invalid_run = session.scalar(
            select(RecipeRun.id)
            .where(
                RecipeRun.installation_id.in_([row[0] for row in installations]),
                RecipeRun.state.not_in(ALL_RUN_STATES),
            )
            .limit(1)
        )
        runs = session.execute(
            select(
                RecipeRun.id,
                RecipeRun.installation_id,
                RecipeRun.plan["model_content_sha256"].as_json(),
            ).where(
                holds_capacity(RecipeRun.state),
                or_(
                    RecipeRun.installation_id.in_([row[0] for row in installations]),
                    RecipeRun.plan["model_content_sha256"].as_string().in_(digests),
                ),
            )
        ).all()
        run_nodes = session.execute(
            select(RunNode.run_id, RunNode.node_id).where(
                RunNode.state == RunState.RUNNING,
                RunNode.run_id.in_([row[0] for row in runs]),
            )
        ).all()
        # A head that reuses a predecessor's build by content has no build
        # row of its own: it runs the images its recipe's builds of the
        # same source produced.
        built = {
            revision_id
            for revision_id, state, _, _ in builds
            if state == RecipeBuildState.SUCCEEDED
        }
        digest_of = {revision_id: digest for revision_id, digest, _ in revisions}
        inherited_images = revision_images(
            session,
            {
                revision_id
                for revision_id, _, is_head in revisions
                if is_head and revision_id not in built
            },
            same_source=True,
        )
        inherited_claims = [
            (digest_of[revision_id], image.archive_sha256, image.image_bytes)
            for revision_id, images in inherited_images.items()
            for image in images
        ]
    if invalid_run is not None:
        # A run in a state this vocabulary does not know is left out of the
        # local state; it does not take the whole library down with it.
        _note_unreadable("recipe run state", str(invalid_run), "unknown state")

    revision_digests = {revision_id: digest for revision_id, digest, _ in revisions}
    head_digests = {digest for _, digest, is_head in revisions if is_head}
    # Two kinds of fact about a digest. Cache facts are the artifact sets and
    # download requests that hold its bytes; asset facts are what was built,
    # installed or run from them. A recipe is as ready as the lower of the two
    # (see _fold_local_facts); every other digest keeps the highest.
    cache_facts: dict[str, LibraryLocalState] = {}
    asset_facts: dict[str, LibraryLocalState] = {}
    for set_id, model_digest, set_state, _manifest in cache_sets:
        controller = _controller_state(
            {
                "cached": "cached",
                "downloading": "preparing",
                "verifying": "preparing",
                "incomplete": "preparing",
                "needs-repair": "failed",
                "failed": "failed",
            },
            set_state,
        )
        self._merge_local(cache_facts, model_digest, controller=controller)
        for recipe_digest in own_digests.get(set_id, ()):
            self._merge_local(cache_facts, recipe_digest, controller=controller)
        for digest in reference_digests[set_id] & set(digests):
            self._merge_local(cache_facts, digest, controller=controller)
    cache_sets_by_id = {row[0]: row for row in cache_sets}
    for cache_operation in cache_operations:
        operation_id = cache_operation.id
        state = cache_operation.state
        artifact_set_sha256 = cache_operation.artifact_set_sha256
        stored_progress = cache_operation.progress
        digest_values: set[str] = set()
        if artifact_set_sha256:
            digest_values.update(reference_digests.get(artifact_set_sha256, ()))
            cache_set = cache_sets_by_id.get(artifact_set_sha256)
            if cache_set is not None and cache_set[1] is not None:
                digest_values.add(cache_set[1])
            digest_values.update(own_digests.get(artifact_set_sha256, ()))
        # Read complete JSON through the database JSON decoder. Numeric
        # subpath extraction on SQLite converts wide integers to floats
        # before Python can validate their canonical meaning.
        try:
            progress = ModelCacheOperationProgress.model_validate_json(
                canonical_message(stored_progress), strict=True
            )
        except ValidationError as error:
            _note_unreadable(
                "cache progress",
                operation_id,
                "; ".join(
                    f"{issue['loc']}: {issue['type']}"
                    for issue in error.errors(
                        include_input=False,
                        include_context=False,
                        include_url=False,
                    )
                ),
            )
            preparation = None
        except (TypeError, ValueError) as error:
            _note_unreadable("cache progress", operation_id, type(error).__name__)
            preparation = None
        else:
            measured = project_progress_for_state(
                progress.measurement, state, self._clock()
            )
            preparation = self._cache_progress(
                operation_id,
                state,
                phase=progress.measurement.phase,
                completed=progress.measurement.completed_bytes,
                total=progress.measurement.total_bytes,
                rate=measured.smoothed_bytes_per_second,
                eta=measured.eta_seconds,
                wait=read_wait(cache_operation),
            )
        if state in model_cache_states.words(LifecycleState.CANCELLED):
            # An operator's cancel says nothing about what is held: the cache
            # set decides, and with none the digest reads not cached.
            continue
        controller = (
            "preparing"
            if state in model_cache_states.LIVE
            else ("cached" if state == "succeeded" else "failed")
        )
        for digest in digest_values & requested_digests:
            self._merge_local(
                cache_facts,
                digest,
                controller=controller,
                preparation=preparation,
            )
    for build_revision_id, build_state, _layout, _bytes in builds:
        controller = _controller_state(
            {
                "planned": "preparing",
                "building": "preparing",
                "succeeded": "cached",
                "failed": "failed",
            },
            build_state,
        )
        self._merge_local(
            asset_facts,
            revision_digests.get(build_revision_id),
            controller=controller,
        )
    installation_revision: dict[str, str] = {}
    installation_model: dict[str, str] = {}
    for (
        installation_id,
        installation_revision_id,
        installation_state,
        installation_model_digest,
    ) in installations:
        if installation_model_digest is not None:
            installation_model[installation_id] = installation_model_digest
        controller = _controller_state(
            {
                InstallationState.PLANNED: "preparing",
                InstallationState.INSTALLING: "preparing",
                InstallationState.INSTALLED: "cached",
                InstallationState.PARTIAL: "preparing",
                InstallationState.FAILED: "failed",
                InstallationState.UNINSTALLED: "unknown",
            },
            adopt_machine_state(InstallationState, installation_state)
            or installation_state,
        )
        installation_revision[installation_id] = installation_revision_id
        if (
            adopt_machine_state(InstallationState, installation_state)
            not in INSTALLATION_ACTIVE
        ):
            # Only an active installation says what is cached now: the
            # retention uninstall after 24 h must not pull a recipe down.
            continue
        self._merge_local(
            asset_facts,
            revision_digests.get(installation_revision_id),
            controller=controller,
        )
        # The Sparks of an active installation hold the models of its artifact set.
        installed_set = recipe_sets.get(
            revision_digests.get(installation_revision_id, "")
        )
        for model_digest in reference_digests.get(installed_set or "", ()):
            self._merge_local(
                asset_facts,
                model_digest,
                controller=cast(
                    LibraryControllerState, LibraryCacheState.NOT_CACHED.value
                ),
                installed_on_sparks=True,
            )
            held = asset_facts[model_digest]
            if held.controller == AssetAvailability.UNKNOWN.value:
                held.controller = cast(
                    LibraryControllerState, LibraryCacheState.NOT_CACHED.value
                )
    nodes_by_run: dict[str, list[str]] = {}
    for run_id, node_id in run_nodes:
        nodes_by_run.setdefault(run_id, []).append(node_id)
    for run_id, installation_id, stored_digest in runs:
        model_digest = stored_digest
        if model_digest is not None and not isinstance(model_digest, str):
            _note_unreadable("recipe run model digest", run_id, repr(model_digest))
            model_digest = None
        nodes = nodes_by_run.get(run_id, [])
        if model_digest is not None:
            self._merge_local(
                asset_facts,
                model_digest,
                controller="cached",
                running_on=nodes,
            )
        installed_revision_id = installation_revision.get(installation_id)
        installed_digest = (
            revision_digests.get(installed_revision_id)
            if installed_revision_id is not None
            else None
        )
        # A run serves its recipe and the model its installation recorded,
        # whether or not its plan names one or its recipe is still the head.
        for served in (installed_digest, installation_model.get(installation_id)):
            self._merge_local(
                asset_facts,
                served,
                controller=LibraryCacheState.CACHED.value,
                running_on=nodes,
            )
    claims = _image_claims(
        head_digests,
        builds=[
            (revision_digests.get(revision_id), layout, size)
            for revision_id, state, layout, size in builds
            if state == RecipeBuildState.SUCCEEDED
        ],
        inherited=inherited_claims,
    )
    presence = (
        self._image_presence.lookup(
            {key for _, key in claims}, budget_seconds=self._image_budget
        )
        if self._image_presence is not None
        else None
    )
    if presence is not None:
        # A head that runs an image by its content (its own build, or one a
        # sibling recipe built from the same pinned image) is as built as that
        # image is present: the image is the asset fact.
        for digest, key in _image_claims(
            head_digests, builds=(), inherited=inherited_claims
        ):
            if presence[key].state == "present":
                self._merge_local(
                    asset_facts, digest, controller=LibraryCacheState.CACHED.value
                )
    for recipe_digest in asset_facts.keys() & (recipe_sets.keys() | unresolved):
        # A recipe with built or running assets but no cache fact: its own set
        # resolves and has no row (not cached), or does not resolve (unknown).
        cache_facts.setdefault(
            recipe_digest,
            LibraryLocalState(
                controller=AssetAvailability.UNKNOWN.value
                if recipe_digest in unresolved
                else LibraryCacheState.NOT_CACHED.value
            ),
        )
    result = _fold_local_facts(
        cache_facts, asset_facts, recipe_digests=set(revision_digests.values())
    )
    if presence is not None:
        self._apply_image_presence(
            result, head_digests=head_digests, claims=claims, presence=presence
        )
    return result


def _image_claims(
    head_digests: set[str],
    *,
    builds: Sequence[tuple[str | None, object, object]],
    inherited: Sequence[tuple[str, object, object]],
) -> list[tuple[str, ImageKey]]:
    """The (recipe digest, stored image) pairs the Library asks presence about."""

    claims: list[tuple[str, ImageKey]] = []
    for digest, layout, size in (*builds, *inherited):
        if digest in head_digests and isinstance(layout, str) and type(size) is int:
            claims.append((digest, (layout, size)))
    return claims


def _apply_image_presence(
    result: dict[str, LibraryLocalState],
    *,
    head_digests: set[str],
    claims: Sequence[tuple[str, ImageKey]],
    presence: Mapping[ImageKey, ImagePresence],
) -> None:
    """Demote a cached recipe whose stored image is gone; name what is not known.

    Only the images of the recipes the Library lists are asked about, once
    each, within the image budget. A stored image that cannot be read is not
    an absent one: it is named, per recipe, instead of failing the whole
    Library or reading as a cache miss that a download would never repair.
    An image whose answer is not yet in is reported as ``unknown`` rather
    than as stored or absent.
    """
    available: set[str] = set()
    unreadable: dict[str, str] = {}
    unknown: set[str] = set()
    for digest, key in claims:
        answer = presence[key]
        if answer.state == "present":
            available.add(digest)
        elif answer.state == "unreadable":
            unreadable[digest] = f"image unreadable: {answer.code}"[:64]
        elif answer.state == "unknown":
            unknown.add(digest)
    for digest in head_digests:
        if digest in available:
            continue
        local = result.get(digest)
        if digest in unreadable:
            local = result.setdefault(
                digest, LibraryLocalState(controller=AssetAvailability.UNKNOWN.value)
            )
            local.controller = LibraryCacheState.FAILED.value
            local.preparation = LibraryLocalProgress(
                state=LifecycleState.FAILED, phase=unreadable[digest]
            )
        elif local is not None and local.controller == LibraryCacheState.CACHED.value:
            local.controller = (
                AssetAvailability.UNKNOWN.value
                if digest in unknown
                else LibraryCacheState.NOT_CACHED.value
            )

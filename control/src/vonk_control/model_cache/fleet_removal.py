"""Request-led fleet removal using the existing NAS, uninstall and store owners."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, cast

from sqlalchemy import or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, load_only
from vonk_forge_contracts import ModelDefinition

from vonk_agent_protocol.agent_words import Disposition, RunSwitchReasonScopeName
from vonk_agent_protocol.inventory import ModelStoreObject
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
)
from vonk_agent_protocol.reason_codes.admission import UninstallPlanCode
from vonk_agent_protocol.reason_codes.evidence import ArtifactLifecycleCode
from vonk_agent_protocol.reason_codes.model_cache import ModelCacheCode
from vonk_agent_protocol.state_machines import InstallationState
from vonk_control.admission_locking import ConstraintReplay, admitting
from vonk_control.agent_operation_facts import aware
from vonk_control.artifact_jobs.lifecycle import (
    ArtifactLifecycleError,
    ArtifactReferenceUnverified,
)
from vonk_control.cache_removal_review import (
    CacheAssetDisposition,
    CacheRemovalBlocker,
    CacheRemovalReview,
    CacheRemovalReviewContent,
    seal_cache_removal_review,
)
from vonk_control.catalog.queries import active_head_revision
from vonk_control.catalog.revision_contract import read_catalog_document
from vonk_control.conditional_update import conditional_update
from vonk_control.content_identity import installations_using_models, recipes_bound_to
from vonk_control.inventory.repository import spark_model_objects
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    read_or_rebuild,
    retire_as_unknown,
)
from vonk_control.model_cache.contract import CacheManifest, CacheOperationKind
from vonk_control.model_cache.errors import ModelCacheConflictInvalid
from vonk_control.model_cache.fleet_removal_contract import (
    FLEET_REMOVAL_DEADLINE,
    FleetModelRemovalCheckpoint,
    FleetModelRemovalEffects,
    FleetRemovalInstallation,
    FleetRemovalObject,
    FleetRemovalObservationIssue,
    FleetRemovalTarget,
)
from vonk_control.model_cache.fleet_removal_contract import FleetRemovalDisposition as D
from vonk_control.model_cache.fleet_removal_contract import FleetRemovalReason as R
from vonk_control.model_cache.lineage import (
    lineage_contents,
    model_sets,
)
from vonk_control.model_cache.persistence import (
    _operation_removal,
    _write_operation_payload,
)
from vonk_control.model_cache.removal_execution import _untouched
from vonk_control.model_cache.source_helpers import _model_selector, _request_key
from vonk_control.model_cache.views import CacheOperationView, ModelCacheRemovalScope
from vonk_control.models.cache import (
    ArtifactLifecycleGate,
    ModelCacheOperation,
    ModelCacheSet,
    ModelCacheSetArtifact,
)
from vonk_control.models.catalog import (
    CatalogDocumentRevision,
    CatalogRecipeModelReference,
)
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
)
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.telemetry import NodeInventorySnapshot
from vonk_control.recipe_operations.errors import RecipeRequestInvalid
from vonk_control.recipe_operations.execution_contract import (
    parse_stored_installation_plan,
)
from vonk_control.recipe_operations.failed_run_stops import (
    FailedRunStopRefused,
    stop_failed_runs,
)
from vonk_control.recipe_operations.impact_plans import UninstallPlan
from vonk_control.runs.states import (
    ACTIVE_RUN_STATES,
    UNPROVEN_ENDED_RUN_STATES,
)
from vonk_control.strict_json import read_stored_model, serialize_json_value
from vonk_control.unused_storage_collection.evidence import _Evidence
from vonk_control.unused_storage_collection.references import (
    _installation_kept,
    _installation_pointing,
)

if TYPE_CHECKING:
    from vonk_control.model_cache.service import ModelCacheService


def _model_objects(
    session: Session,
    digest: str,
    *,
    observation_issues: list[FleetRemovalObservationIssue] | None = None,
) -> tuple[set[str], set[str], frozenset[str] | None]:
    """The model's objects, those among them that a kept set also contains, and
    the files its catalog documents list (``None`` when one cannot be read, so
    nothing narrows a later set read by them).

    Sharing is set membership: an object is kept when a cached set outside the
    model's own sets lists it. A catalog file that no kept set contains is
    unused, whichever revision declared it.
    """

    issues: list[FleetRemovalObservationIssue] = []
    contents = lineage_contents(session, digest)
    target_objects: set[str] = set()
    documents_readable = True
    for revision, current_head in session.execute(
        select(CatalogDocumentRevision, active_head_revision()).where(
            CatalogDocumentRevision.kind == RunSwitchReasonScopeName.MODEL,
            CatalogDocumentRevision.content_digest.in_(sorted(contents)),
        )
    ):
        model = read_or_rebuild(
            kind=CatalogDocumentRevision.__tablename__,
            subject=revision.id,
            read=partial(read_catalog_document, revision),
        )
        if isinstance(model, Residue):
            documents_readable = False
            # Only damage to the requested head makes its objects unknown;
            # cached sets list their own members independently.
            if current_head and revision.content_digest == digest:
                issues.append(_observation_issue(model, note=model.note))
            continue
        assert isinstance(model, ModelDefinition)
        target_objects.update(file.sha256 for file in model.files)
    catalog_files = frozenset(target_objects) if documents_readable else None
    owned = model_sets(session, contents, files=catalog_files).owned
    for row in session.scalars(
        select(ModelCacheSet).where(ModelCacheSet.artifact_set_sha256.in_(owned))
    ):
        manifest = read_or_rebuild(
            kind=ModelCacheSet.__tablename__,
            subject=row.artifact_set_sha256,
            read=partial(
                read_stored_model, CacheManifest, row.manifest, from_json=True
            ),
        )
        if isinstance(manifest, Residue):
            issues.append(_observation_issue(manifest))
            continue
        target_objects.update(artifact.sha256 for artifact in manifest.artifacts)
    shared: set[str] = set()
    if target_objects:
        shared.update(
            session.scalars(
                select(ModelCacheSetArtifact.artifact_sha256)
                .where(
                    ModelCacheSetArtifact.artifact_sha256.in_(sorted(target_objects)),
                    ModelCacheSetArtifact.artifact_set_sha256.not_in(owned),
                )
                .distinct()
            )
        )
    if observation_issues is not None:
        observation_issues.extend(issues)
    elif issues:
        # Mutating consumers require complete references; review collects the
        # same typed unknowns without granting authority from missing evidence.
        raise ArtifactReferenceUnverified(
            ArtifactLifecycleCode.REFERENCE_SCAN_FAILED,
            issues[0].detail,
            retryable=True,
        )
    return target_objects, shared, catalog_files


def model_installations(
    session: Session,
    contents: Collection[str],
    sets: Collection[str],
    *,
    ids_only: bool = False,
) -> tuple[RecipeInstallation, ...]:
    """The installations (not uninstalled) that use this Model.

    An installation uses the model when its recorded model set is one of the
    model's sets (a reused set never names the model in the other columns) or
    its model columns name it. ``ids_only`` loads only their ids.
    """

    return tuple(
        session.scalars(
            select(RecipeInstallation)
            .options(*((load_only(RecipeInstallation.id),) if ids_only else ()))
            .where(
                RecipeInstallation.state != InstallationState.UNINSTALLED,
                or_(
                    RecipeInstallation.model_artifact_set_sha256.in_(sorted(sets)),
                    RecipeInstallation.id.in_(
                        sorted(installations_using_models(session, contents))
                    ),
                ),
            )
            .order_by(RecipeInstallation.id)
        )
    )


def model_reference(
    session: Session,
    contents: Collection[str],
    sets: Collection[str],
    installations: Collection[str],
    evidence: _Evidence,
) -> str | None:
    """Why a saved profile or live work keeps this Model; ``None`` when nothing does.

    The only Model-level test of "referenced", for both removal reviews. A
    Model is named by its identity only: its lineage ``contents`` and its own
    cached ``sets``. A file it shares with another Model never makes it
    referenced (a tokenizer shared with a loaded Model kept an unused one,
    #2354); removal keeps shared files per object instead. ``installations``
    are those using the Model (:func:`model_installations`).
    """

    names = {*contents, *sets}
    if names & evidence.pointed_models:
        recipes = {
            (publisher, slug)
            for publisher, slug in session.execute(
                select(CatalogDocumentRevision.publisher, CatalogDocumentRevision.slug)
                .join(
                    CatalogRecipeModelReference,
                    CatalogRecipeModelReference.recipe_revision_id
                    == CatalogDocumentRevision.id,
                )
                .where(
                    CatalogDocumentRevision.id.in_(sorted(evidence.pointed_ids)),
                    CatalogRecipeModelReference.model_content_digest.in_(
                        sorted(contents)
                    ),
                )
            )
        }
        profiles = tuple(
            sorted(
                {
                    name
                    for recipe in recipes
                    for name, _sparks in (evidence.pointers or {}).get(recipe, ())
                }
            )
        )
        if profiles:
            return "Saved profiles naming this model: " + ", ".join(profiles) + "."
        return "A loaded profile names this model."
    if names & evidence.operations:
        return "A live operation names this model."
    running = session.scalar(
        select(RecipeRun.id)
        .where(
            RecipeRun.installation_id.in_(sorted(installations)),
            RecipeRun.state.in_(ACTIVE_RUN_STATES),
        )
        .limit(1)
    )
    if running is not None:
        return "A running workload uses this model."
    return None


def _observation_issue(
    residue: Residue, *, note: str = ""
) -> FleetRemovalObservationIssue:
    # Only callers with safe, input-free diagnostics supply a note.
    note = f"{note} " if note else ""
    return FleetRemovalObservationIssue(
        kind=residue.kind,
        subject=residue.subject,
        reason=residue.reason,
        detail=(
            f"{residue.kind} {residue.subject}: {residue.reason}. "
            f"{note}Refresh owner evidence and review again."
        ),
    )


def _installation_recipes(
    session: Session, installations: tuple[RecipeInstallation, ...]
) -> frozenset[tuple[str, str]]:
    """The (publisher, slug) of the recipes these installations run."""

    if not installations:
        return frozenset()
    return frozenset(
        (publisher, slug)
        for publisher, slug in session.execute(
            select(
                CatalogDocumentRevision.publisher, CatalogDocumentRevision.slug
            ).where(
                CatalogDocumentRevision.id.in_(
                    sorted({row.recipe_revision_id for row in installations})
                )
            )
        )
    )


_KEPT = "A saved or loaded profile, live operation or pin names this model."


def _stops_first(plan: UninstallPlan) -> bool:
    """Only failed or lost runs block this uninstall.

    Nothing wants such a run, so the installation is idle: fleet removal
    queues each run's exact Stop first (only its Spark proves the process
    gone) and uninstalls once the runs are recorded stopped.
    """

    return (
        bool(plan.active_runs)
        and not plan.active_runs_truncated
        and all(item.code == UninstallPlanCode.ACTIVE_RUN for item in plan.blockers)
        and all(run.state in UNPROVEN_ENDED_RUN_STATES for run in plan.active_runs)
    )


class FleetRemovalMixin:
    def _fleet_effects(
        self, session: Session, digest: str, *, shared_objects: set[str] | None = None
    ) -> FleetModelRemovalEffects:
        cache = cast("ModelCacheService", self)
        issues: list[FleetRemovalObservationIssue] = []
        target_objects, shared, catalog_files = _model_objects(
            session, digest, observation_issues=issues
        )
        if shared_objects is not None:
            shared_objects.update(shared)
        # Provenance is not identity. Include every cached set the Library
        # shows for this model, including variants whose executable plan uses
        # a subset of its files and sets first downloaded under an earlier
        # revision of it.
        contents = lineage_contents(session, digest)
        sets, kept_sets = model_sets(session, contents, files=catalog_files)
        using = model_installations(session, contents, sets)
        # Only these recipes can name the model: those bound to it and those
        # its installations run.
        evidence = _Evidence.read(
            session,
            cache._clock(),
            recipes=recipes_bound_to(session, contents)
            | _installation_recipes(session, using),
        )
        readable = evidence.application_references_readable
        reference = model_reference(
            session, contents, sets, [row.id for row in using], evidence
        )
        protected = reference is not None
        keep_detail = reference or _KEPT
        if not readable or issues:
            protected = True
            keep_detail = "Model content references are unavailable; review will recheck owner evidence."
        installations: dict[str, list[FleetRemovalInstallation]] = {}
        lifecycle = cache._fleet_uninstaller.lifecycle
        for installation in using:
            plan = read_or_rebuild(
                kind=RecipeInstallation.__tablename__,
                subject=installation.id,
                read=partial(
                    parse_stored_installation_plan,
                    installation.plan,
                    for_uninstall=True,
                ),
            )
            if isinstance(plan, Residue):
                issues.append(_observation_issue(plan))
                protected = True
                keep_detail = "Installation model references are unavailable; refresh owner evidence."
                continue
            detail = _installation_kept(session, installation.id, evidence)
            saved = _installation_pointing(
                session, installation.id, evidence, evidence.pointers
            )
            if saved:
                detail = "saved profiles: " + ", ".join(saved)
            uninstall = (
                None
                if lifecycle is None
                else read_or_rebuild(
                    kind=RecipeInstallation.__tablename__,
                    subject=installation.id,
                    read=partial(
                        lifecycle._uninstall_plan_in_session,
                        session,
                        installation.id,
                        lock=False,
                        preserve_model_files=True,
                    ),
                )
            )
            if isinstance(uninstall, Residue):
                issues.append(_observation_issue(uninstall))
                uninstall = None
            if uninstall is None:
                detail = "Installation removal owner unavailable."
            elif not uninstall.allowed and not _stops_first(uninstall):
                detail = "; ".join(item.detail for item in uninstall.blockers)
            if detail is not None:
                protected = True
                if keep_detail == _KEPT:
                    # The model is kept for this installation: say why.
                    keep_detail = f"Installation {installation.id}: {detail}."
            effect = FleetRemovalInstallation(
                installation_id=installation.id,
                plan_digest=None if uninstall is None else uninstall.plan_digest,
                disposition=D.REMOVE if detail is None else D.RETAIN,
                reason=R.UNUSED if detail is None else R.REFERENCED,
                detail="Unused installation; remove through uninstall."
                if detail is None
                else detail,
            )
            for node_id in session.scalars(
                select(InstallationNode.node_id)
                .where(InstallationNode.installation_id == installation.id)
                .order_by(InstallationNode.node_id)
            ):
                installations.setdefault(node_id, []).append(effect)
        targets: list[FleetRemovalTarget] = []
        for node_id in session.scalars(
            select(AgentNode.node_id)
            .where(AgentNode.revoked_at.is_(None))
            .order_by(AgentNode.node_id)
        ):
            held = spark_model_objects(session, node_id, now=cache._clock())
            available = held is not None
            objects = [
                ModelStoreObject(sha256=digest, bytes=item.bytes)
                for digest, item in sorted((held or {}).items())
            ]
            # A Spark without a fresh inventory blocks only when it may still
            # use the model: an installation of it lives there. Otherwise its
            # references are known to exclude the model and removal proceeds.
            if not available and node_id in installations:
                issues.append(
                    _observation_issue(
                        retire_as_unknown(
                            NodeInventorySnapshot.__tablename__,
                            node_id,
                            BookkeepingReason.EVIDENCE_UNAVAILABLE,
                            "A fresh model-object inventory is required.",
                        )
                    )
                )
            references_unknown = any(
                issue.kind != NodeInventorySnapshot.__tablename__ for issue in issues
            )
            effects = [
                FleetRemovalObject(
                    object=obj,
                    disposition=D.RETAIN
                    if protected or obj.sha256 in shared
                    else D.REMOVE,
                    reason=R.OBSERVATION_UNAVAILABLE
                    if references_unknown
                    else R.REFERENCED
                    if protected
                    else R.SHARED
                    if obj.sha256 in shared
                    else R.UNUSED,
                    detail=keep_detail
                    if protected
                    else "Another model names this content."
                    if obj.sha256 in shared
                    else "Exclusively owned model object; evict through store retention.",
                )
                for obj in objects
                if obj.sha256 in target_objects
            ]
            targets.append(
                FleetRemovalTarget(
                    node_id=node_id,
                    objects=effects,
                    installations=installations.get(node_id, []),
                    observation_available=available,
                    reclaimable_bytes=sum(
                        item.object.bytes
                        for item in effects
                        if item.disposition == D.REMOVE
                    )
                    if available
                    else None,
                )
            )
        nas_reason = R.UNUSED
        nas_detail = "Remove unshared NAS objects through model cache removal."
        if any(issue.kind != NodeInventorySnapshot.__tablename__ for issue in issues):
            nas_reason, nas_detail = R.OBSERVATION_UNAVAILABLE, keep_detail
        elif protected:
            nas_reason, nas_detail = R.REFERENCED, keep_detail
        elif issues:
            # Acceptance refuses while a Spark that may use the model has a
            # stale inventory, so the review answers the same: wait for its
            # fresh scan.
            nas_reason, nas_detail = R.OBSERVATION_UNAVAILABLE, issues[0].detail
        elif not sets and not kept_sets:
            nas_detail = "No NAS copy of this model is stored."
        elif not sets:
            nas_reason = R.SHARED
            nas_detail = (
                "The NAS copy of this model is also another model's; "
                "removal retains it."
            )
        elif cache._exclusive_nas_objects(session, sets, shared) == set():
            # "Unused" promises NAS bytes to reclaim: sets whose objects are
            # all kept for another model say so instead of removing nothing.
            nas_reason = R.SHARED
            nas_detail = (
                "Every NAS object of this model is shared with another model; "
                "removal drops its cache entries and retains the objects."
            )
        return FleetModelRemovalEffects(
            nas_remove=not protected and not issues,
            nas_reason=nas_reason,
            nas_detail=nas_detail,
            targets=targets,
            observation_issues=issues,
        )

    def _exclusive_nas_objects(
        self, session: Session, sets: tuple[str, ...], shared: set[str]
    ) -> set[str] | None:
        """The objects removing ``sets`` deletes; ``None`` when membership is unknown.

        Unknown membership is the review's own typed blocker and refuses the
        acceptance; it is never read as "nothing to reclaim".
        """
        cache = cast("ModelCacheService", self)
        try:
            with session.begin_nested():
                scope = cache._model_removal_scope_for_sets(session, sets)
        except ArtifactLifecycleError:
            return None
        return set(scope.delete_objects) - shared

    def review_fleet_model_removal(self, selector: str) -> CacheRemovalReview:
        return self._review_fleet_model_removal(selector)[0]

    def _review_fleet_model_removal(
        self, selector: str
    ) -> tuple[CacheRemovalReview, ModelCacheRemovalScope]:
        """The sealed review and the scope it read."""
        cache = cast("ModelCacheService", self)
        shared: set[str] = set()
        review, scope, effects = cache._review_model_removal(
            selector, fleet_shared=shared
        )
        assert effects is not None
        assets = [
            asset.model_copy(
                update={
                    "disposition": CacheAssetDisposition.RETAIN_OBSERVATION_UNAVAILABLE
                    if effects.nas_reason == R.OBSERVATION_UNAVAILABLE
                    else CacheAssetDisposition.RETAIN_REFERENCED
                    if not effects.nas_remove
                    else CacheAssetDisposition.RETAIN_SHARED
                    if asset.sha256 in shared
                    else asset.disposition
                }
            )
            for asset in review.assets
        ]
        candidates = [
            asset.available_bytes
            for asset in assets
            if asset.kind == "model-object"
            and asset.disposition == CacheAssetDisposition.REMOVE
        ]
        reclaimable = (
            None
            if effects.nas_reason == R.OBSERVATION_UNAVAILABLE
            or any(value is None for value in candidates)
            else sum(value for value in candidates if value is not None)
        )
        sealed = seal_cache_removal_review(
            CacheRemovalReviewContent.model_validate(
                {
                    **review.model_dump(
                        exclude={
                            "review_digest",
                            "submittable",
                            "fleet",
                            "assets",
                            "nas_reclaimable_bytes",
                            "blockers",
                        }
                    ),
                    "fleet": effects,
                    "blockers": [
                        *review.blockers,
                        *(
                            CacheRemovalBlocker(
                                code=ArtifactLifecycleCode.REFERENCE_SCAN_FAILED,
                                detail=issue.detail,
                                retryable=True,
                            )
                            for issue in effects.observation_issues
                        ),
                    ],
                    "assets": assets,
                    "nas_reclaimable_bytes": reclaimable,
                }
            )
        )
        return sealed, scope

    def remove_fleet_model_selector(
        self, selector: str, *, actor: str, request_key: str, review_digest: str
    ) -> CacheOperationView:
        cache = cast("ModelCacheService", self)
        key = _request_key(request_key)
        selector = _model_selector(selector).casefold()
        with cache._session() as session:
            existing = session.scalar(
                select(ModelCacheOperation).where(
                    ModelCacheOperation.request_key == key
                )
            )
            if existing is not None:
                payload = _operation_removal(existing)
                if (
                    isinstance(payload, Residue)
                    or payload.fleet is None
                    or payload.review_digest != review_digest
                ):
                    raise ModelCacheConflictInvalid(
                        ModelCacheCode.REQUEST_KEY_REUSED,
                        "Request key belongs to another removal scope or review.",
                    )
                return cache._replay_model_removal(
                    existing,
                    actor=actor,
                    selector=selector,
                    fleet=True,
                    review_digest=review_digest,
                )
        review, reviewed_scope = cache._review_fleet_model_removal(selector)
        if review.review_digest != review_digest:
            raise ModelCacheConflictInvalid(
                ArtifactLifecycleCode.REFERENCE_IDENTITY_MISMATCH,
                "Fleet removal effects changed; a fresh review is available.",
            )
        effects = review.fleet
        assert effects is not None
        # Missing evidence is retained in the review, not permission to infer
        # an empty remote cache. Acceptance requires an exact complete scope.
        if effects.observation_issues:
            raise ModelCacheConflictInvalid(
                ArtifactLifecycleCode.REFERENCE_SCAN_FAILED,
                "Fleet evidence is unavailable; refresh owner evidence and review again.",
            )
        selected = tuple(
            sorted(
                asset.sha256
                for asset in review.assets
                if asset.kind == "model-set" and effects.nas_remove
            )
        )
        # The scope is the one the review read; accept re-reads it under the
        # fences and refuses a difference.
        expected_scope = reviewed_scope if effects.nas_remove else None
        planned_deletes = set(
            () if expected_scope is None else expected_scope.delete_objects
        )
        reviewed_deletes = {
            asset.sha256
            for asset in review.assets
            if asset.kind == "model-object"
            and asset.disposition == CacheAssetDisposition.REMOVE
        }
        try:
            with admitting(), cache._lock, cache._session(write=True) as session:

                def verify(session: Session, _selected: tuple[str, ...]) -> None:
                    current_shared: set[str] = set()
                    current = cache._fleet_effects(
                        session, review.target_identity, shared_objects=current_shared
                    )
                    if (
                        current != effects
                        or planned_deletes - current_shared != reviewed_deletes
                    ):
                        raise ModelCacheConflictInvalid(
                            ArtifactLifecycleCode.REFERENCE_IDENTITY_MISMATCH,
                            "Fleet removal references changed; a fresh review is available.",
                        )

                operation = cache._accept_model_removal(
                    session,
                    actor=actor,
                    request_key=key,
                    selector=selector,
                    model_content_sha256=review.target_identity,
                    selected_sets=selected,
                    expected_scope=expected_scope,
                    review_digest=review_digest,
                    verify=verify,
                    defer_scope=False,
                    fleet=FleetModelRemovalCheckpoint(
                        effects=effects,
                        deadline_at=cache._clock() + FLEET_REMOVAL_DEADLINE,
                    ),
                )
                operation_id = operation.id
        except ConstraintReplay as duplicate:
            return duplicate.replay(
                lambda: cache._model_removal_by_request(
                    key,
                    actor=actor,
                    selector=selector,
                    fleet=True,
                    review_digest=review_digest,
                )
            )
        return cache.get_operation(operation_id)

    def _advance_fleet_removal(self, operation_id: str, *, now: datetime) -> bool:
        cache = cast("ModelCacheService", self)
        with cache._session() as session:
            row = session.get(ModelCacheOperation, operation_id)
            if row is None or row.state not in {
                LifecycleState.QUEUED,
                LifecycleState.RUNNING,
                LifecycleState.BACKOFF,
            }:
                return True
            payload = _operation_removal(row)
            if isinstance(payload, Residue) or payload.fleet is None:
                return True
            if row.next_action_at is not None and aware(row.next_action_at) > now:
                return False
            accepted_at, actor, key = aware(row.created_at), row.actor, row.request_key
            checkpoint = payload.fleet.model_copy(deep=True)
            owned = all(
                (gate := session.get(ArtifactLifecycleGate, ("model-object", digest)))
                is not None
                and gate.removal_owner_kind == "model-cache-operation"
                and gate.removal_owner_id == row.id
                and gate.removal_fence == payload.removal_fence
                and gate.removal_authority_expires_at is not None
                and aware(gate.removal_authority_expires_at) == checkpoint.deadline_at
                for digest in checkpoint.removal_objects
            )
        if not owned:
            cache._defer_model_removal(
                operation_id,
                detail="Fleet removal lost its exact object authority; a fresh review is required.",
                cause=Disposition.FAIL,
            )
            return False
        if now >= checkpoint.deadline_at:
            cache._defer_model_removal(
                operation_id,
                detail="Fleet removal deadline expired; unfinished effects remain visible in its receipt.",
                cause=Disposition.FAIL,
            )
            return False
        # A removal that already deletes NAS bytes finishes: a load that names the
        # model by then downloads it again.
        if checkpoint.effects.nas_remove and _untouched(payload):
            with cache._session() as session:
                current_effects = cache._fleet_effects(
                    session, payload.model_content_sha256 or ""
                )
            if current_effects.observation_issues:
                cache._defer_model_removal(
                    operation_id,
                    detail=current_effects.observation_issues[0].detail,
                    cause=Disposition.WAIT,
                )
                return False
            # Our own unfinished uninstall is a dependency; its job deliberately
            # protects bytes. Current profile/pin/workload protection is final.
            if not current_effects.nas_remove and not any(
                target.installations for target in current_effects.targets
            ):
                cache._defer_model_removal(
                    operation_id,
                    detail=current_effects.nas_detail,
                    cause=Disposition.FAIL,
                )
                return False
        lifecycle = cache._fleet_uninstaller.lifecycle
        pending: str | None = None
        seen: set[str] = set()
        # Uninstalls of the same model share content references. Observe one
        # existing child before starting its sibling, so the parent's children
        # never compete with themselves and no slot is held while waiting.
        for target in checkpoint.effects.targets:
            if pending is not None:
                break
            for effect in target.installations:
                if pending is not None:
                    break
                installation_id = effect.installation_id
                if (
                    effect.disposition != D.REMOVE
                    or installation_id in seen
                    or installation_id in checkpoint.completed_installations
                ):
                    continue
                seen.add(installation_id)
                with cache._session() as session:
                    installation = session.get(RecipeInstallation, installation_id)
                    if (
                        installation is not None
                        and installation.state == InstallationState.UNINSTALLED
                    ):
                        checkpoint.completed_installations.append(installation_id)
                        continue
                if lifecycle is None:
                    pending = "Waiting for the installation removal owner."
                    continue
                child_key = str(uuid.uuid5(uuid.UUID(key), installation_id))
                with cache._session() as session:
                    child = session.scalar(
                        select(Job).where(Job.request_id == child_key)
                    )
                    if child is not None:
                        # A live uninstall (any state that has not ended) is
                        # its worker's; a succeeded one shows as uninstalled
                        # on the next pass.
                        if child.state not in job_states.LIVE and not (
                            job_states.means(child.state, LifecycleState.SUCCEEDED)
                        ):
                            cache._defer_model_removal(
                                operation_id,
                                detail=f"Uninstall {child.id} ended {child.state}; inspect its receipt before a fresh request.",
                                cause=Disposition.FAIL,
                            )
                            return False
                        pending = f"Waiting for uninstall {child.id}; its existing worker owns recovery."
                        continue

                # An idle installation's failed or lost runs are stopped first:
                # only their Spark proves the process gone. A Stop that ended
                # without proof leaves the run lost, and the next pass sends a
                # fresh one.
                try:
                    stopping = stop_failed_runs(
                        cache._sessions, lifecycle, installation_id, actor=actor
                    )
                except FailedRunStopRefused as error:
                    # Newer intent owns the Sparks: the removal ends with its
                    # evidence instead of holding them for its deadline.
                    cache._defer_model_removal(
                        operation_id,
                        detail=f"Installation {installation_id}: {error}.",
                        cause=Disposition.FAIL,
                    )
                    return False
                if stopping:
                    pending = f"Stopping the failed runs of installation {installation_id}; uninstall follows once they are recorded stopped."
                    continue

                # Re-plan on conflict, once per worker pass: uninstall plans
                # for itself. New references shrink the permitted effects;
                # they never expand consent.
                def unused(
                    session: Session, installation_id: str = installation_id
                ) -> None:
                    evidence = _Evidence.read(session, now)
                    why = _installation_kept(session, installation_id, evidence)
                    if why is not None or _installation_pointing(
                        session, installation_id, evidence, evidence.pointers
                    ):
                        raise ModelCacheConflictInvalid(
                            ModelCacheCode.REMOVAL_REFERENCED,
                            why or "A saved profile names the installation.",
                        )

                try:
                    lifecycle.uninstall(
                        installation_id,
                        actor=actor,
                        request_id=child_key,
                        unattended_guard=unused,
                        preserve_model_files=True,
                    )
                except RecipeRequestInvalid as error:
                    if error.typed_reason != InvalidRequestReason.SUPERSEDED:
                        raise
                    pending = f"Uninstall {installation_id} refused: {error}"
                    continue
                pending = f"Waiting for uninstall {installation_id} and exact Spark confirmation."
        if pending is None:
            with cache._session() as session:
                for target in checkpoint.effects.targets:
                    if target.node_id in checkpoint.confirmed_nodes:
                        continue
                    wanted = {
                        item.object.sha256
                        for item in target.objects
                        if item.disposition == D.REMOVE
                    }
                    if not wanted:
                        checkpoint.confirmed_nodes.append(target.node_id)
                        continue
                    observed = spark_model_objects(
                        session, target.node_id, now=now, received_after=accepted_at
                    )
                    if observed is None:
                        pending = f"Waiting for fresh model-store evidence from Spark {target.node_id}; next inventory resumes removal."
                        continue
                    if wanted & observed.keys():
                        pending = f"Waiting for Spark {target.node_id} store retention to evict the reviewed objects; next inventory confirms removal."
                    else:
                        checkpoint.confirmed_nodes.append(target.node_id)
        try:
            with admitting(), cache._session(write=True) as session:
                row = session.get(ModelCacheOperation, operation_id)
                if row is None or row.state not in {
                    LifecycleState.QUEUED,
                    LifecycleState.RUNNING,
                    LifecycleState.BACKOFF,
                }:
                    return False
                current = _operation_removal(row)
                if isinstance(current, Residue):
                    return False
                if current.removal_fence != payload.removal_fence:
                    return False
                changed_at = aware(cache._clock())
                previous = aware(row.updated_at)
                if changed_at <= previous:
                    changed_at = previous + timedelta(microseconds=1)
                fence_matches = (
                    ModelCacheOperation.fence.is_(None)
                    if row.fence is None
                    else ModelCacheOperation.fence == row.fence
                )
                updated_payload = serialize_json_value(
                    _write_operation_payload(
                        CacheOperationKind.REMOVE,
                        current.model_copy(update={"fleet": checkpoint}),
                    )
                )
                won = conditional_update(
                    session,
                    update(ModelCacheOperation)
                    .where(
                        ModelCacheOperation.id == operation_id,
                        ModelCacheOperation.kind == CacheOperationKind.REMOVE,
                        ModelCacheOperation.state == row.state,
                        ModelCacheOperation.attempt == row.attempt,
                        fence_matches,
                        ModelCacheOperation.updated_at == row.updated_at,
                        ModelCacheOperation.payload["removal_fence"].as_string()
                        == current.removal_fence,
                    )
                    .values(payload=updated_payload, updated_at=changed_at),
                )
                if not won:
                    return False
        except OperationalError as error:
            if getattr(error.orig, "sqlstate", None) == "55P03":
                return False
            raise
        if pending is not None:
            cache._defer_model_removal(
                operation_id, detail=pending, cause=Disposition.WAIT
            )
            return False
        return True

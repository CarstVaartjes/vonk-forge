"""Artifact reference scan: image references."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.reason_codes.evidence import ArtifactLifecycleCode
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.artifact_jobs.lifecycle import ArtifactReferenceUnverified
from vonk_control.artifact_reference_scan.intents import (
    _installation_plan,
    _profile_plan,
    _run_switch_kinds,
    _run_switch_plan,
    _run_switch_runtime_image_intent,
)
from vonk_control.artifact_reference_scan.model_sets import (
    _protect_saved,
    _selectors_revisions,
)
from vonk_control.artifact_reference_scan.types import (
    _ACTIVE_ARTIFACT_JOBS,
    _ACTIVE_INSTALLATIONS,
    _ACTIVE_PROFILE_APPLICATIONS,
    _ACTIVE_RUN_SWITCH_JOBS,
    ArtifactReferenceFinding,
    _finding,
    _reason_projection,
)
from vonk_control.machine_states import DISTRIBUTION_HELD
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun
from vonk_control.models.fleet import FleetProfile, FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.models.operations import ArtifactDistributionAssignment
from vonk_control.recipe_image_availability.contracts import OPERATION_KIND
from vonk_control.reference_facts import profiles_naming
from vonk_control.revision_images import revision_images
from vonk_control.runs.states import may_have_process
from vonk_control.runtime_image_preparation.contracts import (
    read_runtime_image_reference_intent,
)

_UNREADABLE_INSTALLATION = (
    "installation plan is unreadable; it keeps the image its row names"
)


def _installation_archives(
    session: Session, installation: RecipeInstallation, selected: set[str]
) -> tuple[set[str], bool]:
    """The selected archives an installation's plan runs, and whether it was read.

    An unreadable plan keeps only its own subject: the archives of its
    recipe's builds of the image its row names, or every selected archive when
    no build explains that image.
    """

    plan = _installation_plan(installation)
    if plan is not None:
        return selected & {
            compiled.runtime_image.oci_layout_sha256
            for compiled in plan.compiled_execution_plans.values()
        }, True
    revision = installation.recipe_revision_id
    known = {
        image.archive_sha256
        for image in revision_images(session, [revision]).get(revision, ())
        if image.image_digest == installation.image_digest
    }
    return (selected & known if known else set(selected)), False


def runtime_image_reference_findings(
    session: Session, archive_digests: Iterable[str]
) -> dict[str, tuple[ArtifactReferenceFinding, ...]]:
    """Find typed saved-profile and active owners of exact runtime-image bytes."""

    selected = set(archive_digests)
    findings: dict[str, set[ArtifactReferenceFinding]] = {
        digest: set() for digest in selected
    }
    if not selected:
        return {}

    named = profiles_naming(session)
    resolved = _selectors_revisions(
        session,
        {
            f"{publisher}/{slug}"
            for recipes in named.values()
            for publisher, slug in recipes
        },
    )
    revision_ids = {
        revision.id for revisions in resolved.values() for revision in revisions
    }
    images = revision_images(session, revision_ids) if revision_ids else {}
    archives_by_selector = {
        selector: frozenset(
            image.archive_sha256
            for revision in revisions
            for image in images.get(revision.id, ())
        )
        for selector, revisions in resolved.items()
    }
    for profile in session.scalars(
        select(FleetProfile)
        .options(load_only(FleetProfile.id))
        .where(FleetProfile.id.in_(sorted(named)))
        .order_by(FleetProfile.id)
    ):
        for publisher, slug in sorted(named[profile.id]):
            selector = f"{publisher}/{slug}"
            if not resolved[selector]:
                _protect_saved(findings, profile, "runtime-image", selected)
                continue
            _protect_saved(
                findings,
                profile,
                "runtime-image",
                selected & archives_by_selector[selector],
            )

    def account(value: object) -> None:
        try:
            canonical_message(value)
        except (TypeError, ValueError) as error:
            raise ArtifactReferenceUnverified(
                ArtifactLifecycleCode.REFERENCE_SCAN_FAILED,
                "accepted reference JSON is malformed; removal was deferred",
                retryable=True,
            ) from error

    for application in session.scalars(
        select(FleetProfileApplication)
        .where(FleetProfileApplication.state.in_(_ACTIVE_PROFILE_APPLICATIONS))
        .order_by(FleetProfileApplication.id)
        .execution_options(yield_per=64)
    ):
        account(application.plan)
        for preparation in _profile_plan(application.plan).preparation_decisions:
            archive = preparation.runtime_image.oci_layout_sha256
            if archive in selected:
                findings[archive].add(
                    _finding(
                        "runtime-image",
                        archive,
                        owner_kind="fleet-profile-application",
                        owner_id=application.id,
                        state=application.state,
                        classification="active-work",
                        detail="accepted profile application prepares this runtime image",
                        reason=f"profile application {application.id}",
                    )
                )

    run_switch_kinds = _run_switch_kinds()
    if run_switch_kinds:
        for operation in session.scalars(
            select(Job)
            .where(
                Job.kind.in_(run_switch_kinds),
                Job.state.in_(_ACTIVE_RUN_SWITCH_JOBS),
            )
            .order_by(Job.id)
            .execution_options(yield_per=64)
        ):
            account(operation.payload)
            account(operation.result)
            plan = _run_switch_plan(operation)
            archive = plan.runtime_storage.oci_layout_sha256
            if archive in selected:
                findings[archive].add(
                    _finding(
                        "runtime-image",
                        archive,
                        owner_kind="run-switch-operation",
                        owner_id=operation.id,
                        state=operation.state,
                        classification="active-work",
                        detail="accepted Run/Switch operation uses this runtime image",
                        reason=f"run/switch operation {operation.id}",
                    )
                )
            intent = _run_switch_runtime_image_intent(operation, plan)
            if intent is not None and intent.archive_sha256 in selected:
                findings[intent.archive_sha256].add(
                    _finding(
                        "runtime-image",
                        intent.archive_sha256,
                        owner_kind="run-switch-operation",
                        owner_id=operation.id,
                        state=operation.state,
                        classification="active-work",
                        detail="accepted Run/Switch operation is preparing this runtime image",
                        reason=(
                            f"run/switch operation {operation.id} "
                            "runtime image preparation"
                        ),
                    )
                )

    for installation in session.scalars(
        select(RecipeInstallation)
        .where(RecipeInstallation.state.in_(_ACTIVE_INSTALLATIONS))
        .order_by(RecipeInstallation.id)
        .execution_options(yield_per=64)
    ):
        held, readable = _installation_archives(session, installation, selected)
        for archive in held:
            findings[archive].add(
                _finding(
                    "runtime-image",
                    archive,
                    owner_kind="recipe-installation",
                    owner_id=installation.id,
                    state=installation.state,
                    classification="active-work",
                    detail="accepted installation uses this runtime image"
                    if readable
                    else _UNREADABLE_INSTALLATION,
                    reason=f"installation {installation.id}"
                    + ("" if readable else " (plan unreadable)"),
                )
            )

    for distribution in session.scalars(
        select(ArtifactDistributionAssignment)
        # Expiry is only a serving deadline; it does not fence a stale worker.
        .where(ArtifactDistributionAssignment.state.in_(DISTRIBUTION_HELD))
        .order_by(ArtifactDistributionAssignment.id)
        .execution_options(yield_per=64)
    ):
        if distribution.oci_archive_sha256 in selected:
            findings[distribution.oci_archive_sha256].add(
                _finding(
                    "runtime-image",
                    distribution.oci_archive_sha256,
                    owner_kind="artifact-distribution-assignment",
                    owner_id=distribution.id,
                    state=distribution.state,
                    classification="active-work",
                    detail="accepted distribution assignment retains the runtime image",
                    reason=f"active distribution assignment {distribution.id}",
                )
            )

    active_run = may_have_process(RecipeRun.state)
    run_installation_ids = set(
        session.scalars(select(RecipeRun.installation_id).where(active_run).distinct())
    )
    run_installations = (
        {
            installation.id: installation
            for installation in session.scalars(
                select(RecipeInstallation).where(
                    RecipeInstallation.id.in_(sorted(run_installation_ids))
                )
            )
        }
        if run_installation_ids
        else {}
    )
    for run in session.scalars(
        select(RecipeRun)
        .where(active_run)
        .order_by(RecipeRun.id)
        .execution_options(yield_per=64)
    ):
        installation = run_installations.get(run.installation_id)
        if installation is None:
            raise ArtifactReferenceUnverified(
                ArtifactLifecycleCode.REFERENCE_SCAN_FAILED,
                "active run installation could not be read; removal was deferred",
                retryable=True,
            )
        held, readable = _installation_archives(session, installation, selected)
        for archive in held:
            findings[archive].add(
                _finding(
                    "runtime-image",
                    archive,
                    owner_kind="recipe-run",
                    owner_id=run.id,
                    state=run.state,
                    classification="active-work",
                    detail="active recipe run retains its installed runtime image"
                    if readable
                    else _UNREADABLE_INSTALLATION,
                    reason=f"active run {run.id}"
                    + ("" if readable else " (installation plan unreadable)"),
                )
            )

    operations_active = (
        Job.kind == OPERATION_KIND,
        Job.state.in_(_ACTIVE_ARTIFACT_JOBS),
    )
    revision_runs = _operation_revision_archives(
        session,
        set(
            session.scalars(
                select(Job.authority_revision).where(*operations_active).distinct()
            )
        ),
        selected,
    )

    for operation in session.scalars(
        select(Job)
        .where(*operations_active)
        .order_by(Job.id)
        .execution_options(yield_per=64)
    ):
        payload = operation.payload
        if not isinstance(payload, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]  # stored JSON may not have the shape its column type names
            raise ArtifactReferenceUnverified(
                ArtifactLifecycleCode.REFERENCE_SCAN_FAILED,
                "active artifact operation payload is malformed; removal was deferred",
                retryable=True,
            )
        associated_archives = sorted(
            revision_runs.get(operation.authority_revision, frozenset())
        )
        if associated_archives:
            account(payload)
            for archive in associated_archives:
                findings[archive].add(
                    _finding(
                        "runtime-image",
                        archive,
                        owner_kind="recipe-image-availability-operation",
                        owner_id=operation.id,
                        state=operation.state,
                        classification="active-work",
                        detail="active image preparation is authorized for this revision",
                        reason=(
                            f"active image preparation {operation.id} "
                            "for recipe revision"
                        ),
                    )
                )
        raw_reference = payload.get("image_reference_intent")
        if raw_reference is not None:
            reference = read_runtime_image_reference_intent(raw_reference)
            claim_owner = payload.get("claim_owner")
            if (
                reference is None
                or not isinstance(claim_owner, str)
                or not reference.belongs_to(
                    operation_id=operation.id,
                    recipe_revision_id=operation.authority_revision,
                    attempt=operation.current_attempt,
                    claim_owner=claim_owner,
                )
            ):
                raise ArtifactReferenceUnverified(
                    ArtifactLifecycleCode.REFERENCE_SCAN_FAILED,
                    "active runtime image reference intent is not owned by its current attempt; removal was deferred",
                    retryable=True,
                    reason=WaitReason.SCOPE_CHANGED,
                )
            account(reference)
            if reference.oci_archive_sha256 in selected:
                findings[reference.oci_archive_sha256].add(
                    _finding(
                        "runtime-image",
                        reference.oci_archive_sha256,
                        owner_kind="recipe-image-availability-operation",
                        owner_id=operation.id,
                        state=operation.state,
                        classification="active-work",
                        detail="active image operation has an exact publication intent",
                        reason=f"image publication operation {operation.id}",
                    )
                )
        image_result = payload.get("image_result")
        if isinstance(image_result, Mapping):
            archive = image_result.get("oci_archive_sha256")
            if isinstance(archive, str) and archive in selected:
                account(image_result)
                findings[archive].add(
                    _finding(
                        "runtime-image",
                        archive,
                        owner_kind="recipe-image-availability-operation",
                        owner_id=operation.id,
                        state=operation.state,
                        classification="active-work",
                        detail="active image operation has a verified publication result",
                        reason=f"image operation {operation.id}",
                    )
                )

    return {
        digest: tuple(
            sorted(
                value,
                key=lambda item: (
                    item.classification,
                    item.owner_kind,
                    item.owner_id,
                    item.state,
                    item.detail,
                    item.reason,
                ),
            )
        )
        for digest, value in findings.items()
    }


def runtime_image_reference_reasons(
    session: Session, archive_digests: Iterable[str]
) -> dict[str, tuple[str, ...]]:
    """Project typed runtime-image findings into existing presentation reasons."""

    return _reason_projection(
        runtime_image_reference_findings(session, archive_digests)
    )


def _operation_revision_archives(
    session: Session, revision_ids: set[str], selected: set[str]
) -> dict[str, frozenset[str]]:
    """The selected archives each revision may adopt: what it can run (its
    succeeded builds) and every archive any build of its recipe holds, in any
    state (a building or failed build keeps the verified archive an operation
    adopts). Two batched queries, whatever the number of revisions."""

    if not revision_ids or not selected:
        return {}
    runnable = revision_images(session, revision_ids)
    documents = dict(
        session.execute(
            select(
                CatalogDocumentRevision.id, CatalogDocumentRevision.document_id
            ).where(CatalogDocumentRevision.id.in_(sorted(revision_ids)))
        ).all()
    )
    held: dict[str, set[str]] = {}
    for archive, document_id in session.execute(
        select(RecipeBuild.oci_layout_sha256, CatalogDocumentRevision.document_id)
        .join(
            CatalogDocumentRevision,
            CatalogDocumentRevision.id == RecipeBuild.recipe_revision_id,
        )
        .where(
            RecipeBuild.oci_layout_sha256.in_(sorted(selected)),
            CatalogDocumentRevision.document_id.in_(sorted(set(documents.values()))),
        )
    ):
        if archive is not None:
            held.setdefault(document_id, set()).add(archive)
    return {
        revision_id: frozenset(
            (
                {image.archive_sha256 for image in runnable.get(revision_id, ())}
                | held.get(documents.get(revision_id, ""), set())
            )
            & selected
        )
        for revision_id in revision_ids
    }

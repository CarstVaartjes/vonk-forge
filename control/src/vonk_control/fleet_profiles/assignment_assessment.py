"""Assignment assessment for Fleet profiles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import groupby
from operator import attrgetter

from sqlalchemy import select
from sqlalchemy.orm import Session, defer
from vonk_forge_contracts import RecipeDefinition

from vonk_agent_protocol.state_machines import (
    InstallationState,
    ObservedAssignmentState,
)
from vonk_control.cluster_mappings import mapping_option_choices
from vonk_control.content_identity import catalog_reference_membership
from vonk_control.fleet_profile_contract.definitions import FleetProfileAssignment
from vonk_control.fleet_profile_contract.vocabulary import FleetProfileAssignmentState
from vonk_control.fleet_profiles.contracts import _AssignmentState
from vonk_control.fleet_profiles.dependencies import _ACTIVE_INSTALL_STATES
from vonk_control.fleet_profiles.persistence import _stored_recipe
from vonk_control.fleet_profiles.projection_support import _effective_option_choices
from vonk_control.installations.transitions import IN_FLIGHT
from vonk_control.machine_states import rank_installed
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import (
    STOPPABLE_RUN_STATES,
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    RunNode,
)
from vonk_control.models.fleet import AgentNode
from vonk_control.models.mapping import ClusterMapping, ClusterMappingNode
from vonk_control.preparation_contract import RuntimeImageIdentity
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    installation_matches_runtime_image,
    installation_serves_authorised_ports,
    parse_stored_installation_plan,
)
from vonk_control.recipe_operations.observation_helpers import _run_is_one_shot
from vonk_control.revision_images import revision_source_bundle
from vonk_control.runs.readiness import run_not_ready_for_profile
from vonk_control.stored.states import ClusterMappingState, RecipeBuildState


class ImageBasis(StrEnum):
    """How an assignment without one exact image to hold it to is judged."""

    #: Whatever its load installed: that load's final verification proved it.
    LOADED = "loaded"
    #: As a new load would: a newer build of its recipe replaces its image.
    FRESH = "fresh"


@dataclass
class _AssignmentRows:
    builds: dict[str, tuple[RecipeBuild, ...]]
    mappings: dict[tuple[str, str], tuple[ClusterMapping, ...]]
    mapping_nodes: tuple[ClusterMappingNode, ...]
    installations: dict[tuple[str, str], tuple[RecipeInstallation, ...]]
    installation_nodes: tuple[InstallationNode, ...]
    runs: tuple[RecipeRun, ...]
    run_nodes: tuple[RunNode, ...]
    live_node_ids: set[str]
    revisions: dict[str, CatalogDocumentRevision]


def _assignment_rows(
    session: Session, assignments: Sequence[FleetProfileAssignment]
) -> _AssignmentRows:
    """Read live state once for the distinct revisions and their exact effects."""
    revisions = {item.recipe_revision_id for item in assignments}
    documents = (
        {
            item.id: item
            for item in session.scalars(
                select(CatalogDocumentRevision).where(
                    CatalogDocumentRevision.id.in_(revisions)
                )
            )
        }
        if revisions
        else {}
    )
    builds = tuple(
        session.scalars(
            # A state reads a build's image columns, never its plan or policy.
            select(RecipeBuild)
            .options(defer(RecipeBuild.plan), defer(RecipeBuild.policy_report))
            .where(
                catalog_reference_membership(RecipeBuild.recipe_revision_id, revisions),
                RecipeBuild.state == RecipeBuildState.SUCCEEDED.value,
            )
            .order_by(RecipeBuild.updated_at.desc(), RecipeBuild.id.desc())
        )
    )
    mappings = tuple(
        session.scalars(
            select(ClusterMapping)
            .where(
                catalog_reference_membership(
                    ClusterMapping.recipe_revision_id, revisions
                ),
                ClusterMapping.state == ClusterMappingState.READY.value,
            )
            .order_by(ClusterMapping.updated_at.desc(), ClusterMapping.id.desc())
        )
    )
    mapping_ids = [item.id for item in mappings]
    mapping_nodes = (
        tuple(
            session.scalars(
                select(ClusterMappingNode).where(
                    ClusterMappingNode.mapping_id.in_(mapping_ids)
                )
            )
        )
        if mappings
        else ()
    )
    installations = (
        tuple(
            session.scalars(
                select(RecipeInstallation)
                .where(
                    RecipeInstallation.mapping_id.in_(mapping_ids),
                    catalog_reference_membership(
                        RecipeInstallation.recipe_revision_id, revisions
                    ),
                    RecipeInstallation.state.in_(_ACTIVE_INSTALL_STATES),
                )
                .order_by(
                    RecipeInstallation.updated_at.desc(),
                    RecipeInstallation.id.desc(),
                )
            )
        )
        if mappings
        else ()
    )
    installation_ids = [item.id for item in installations]
    installation_nodes = (
        tuple(
            session.scalars(
                select(InstallationNode).where(
                    InstallationNode.installation_id.in_(installation_ids)
                )
            )
        )
        if installations
        else ()
    )
    runs = (
        tuple(
            session.scalars(
                select(RecipeRun)
                .where(
                    RecipeRun.installation_id.in_(installation_ids),
                    RecipeRun.state.in_(STOPPABLE_RUN_STATES),
                )
                .order_by(RecipeRun.updated_at.desc(), RecipeRun.id.desc())
            )
        )
        if installations
        else ()
    )
    run_nodes = (
        tuple(
            session.scalars(
                select(RunNode).where(RunNode.run_id.in_([item.id for item in runs]))
            )
        )
        if runs
        else ()
    )
    live = (
        set(
            session.scalars(
                select(AgentNode.node_id).where(
                    AgentNode.node_id.in_({item.node_id for item in run_nodes}),
                    AgentNode.revoked_at.is_(None),
                )
            )
        )
        if run_nodes
        else set()
    )
    return _AssignmentRows(
        {
            key: tuple(items)
            for key, items in groupby(
                sorted(builds, key=attrgetter("recipe_revision_id")),
                attrgetter("recipe_revision_id"),
            )
        },
        {
            key: tuple(items)
            for key, items in groupby(
                sorted(mappings, key=attrgetter("recipe_revision_id", "topology_name")),
                attrgetter("recipe_revision_id", "topology_name"),
            )
        },
        mapping_nodes,
        {
            key: tuple(items)
            for key, items in groupby(
                sorted(
                    installations,
                    key=attrgetter("mapping_id", "recipe_revision_id"),
                ),
                attrgetter("mapping_id", "recipe_revision_id"),
            )
        },
        installation_nodes,
        runs,
        run_nodes,
        live,
        documents,
    )


def _plan_is_unreadable(installation: RecipeInstallation) -> bool:
    """Whether the stored installation plan cannot be parsed."""
    try:
        parse_stored_installation_plan(installation.plan)
    except RecipeExecutionContractError:
        return True
    return False


def _runs_image(
    installation: RecipeInstallation, wanted: RuntimeImageIdentity | RecipeBuild
) -> bool:
    """Whether the installation runs ``wanted``, as far as its plan can be read.

    A stored plan that cannot be read is unknown, not another image: it never
    replaces the workload it installed.
    """
    try:
        return installation_matches_runtime_image(
            installation,
            image_digest=wanted.image_digest,
            oci_layout_sha256=wanted.oci_layout_sha256,
            image_bytes=wanted.image_bytes,
        )
    except RecipeExecutionContractError:
        return True


def _assignment_state(
    session: Session,
    assignment: FleetProfileAssignment,
    *,
    image: RuntimeImageIdentity | ImageBasis,
    rows: _AssignmentRows | None = None,
) -> _AssignmentState:
    """The live state of one assignment: whether its workload is served.

    ``image`` is what the installation must run: the exact image a load in
    progress accepted, or an :class:`ImageBasis`.
    """
    rows = rows if rows is not None else _assignment_rows(session, [assignment])
    mappings = rows.mappings.get(
        (assignment.recipe_revision_id, assignment.topology_name), ()
    )
    expected = {
        (node.node_id, node.rank, node.role, node.endpoint_owner)
        for node in assignment.nodes
    }
    recipe_revision = rows.revisions.get(assignment.recipe_revision_id)
    recipe = _stored_recipe(recipe_revision) if recipe_revision else None
    if image is ImageBasis.FRESH:
        # A build of an earlier source bundle, which a republished package leaves
        # behind, is not the recipe's image.
        source = revision_source_bundle(recipe_revision) if recipe_revision else None
        wanted = next(
            (
                item
                for item in rows.builds.get(assignment.recipe_revision_id, ())
                if source is None or item.source_bundle_sha256 == source
            ),
            None,
        )
    else:
        wanted = None if image is ImageBasis.LOADED else image
    # An installation and run made with other option choices are not this
    # assignment's, even for the same recipe revision and Sparks.  A revision
    # that is gone or no longer readable is matched by the choices the
    # assignment stored, so its serving run is still observed as serving.
    wanted_choices = (
        _effective_option_choices(recipe, assignment.option_choices)[0]
        if isinstance(recipe, RecipeDefinition)
        else dict(assignment.option_choices)
    )
    mapping = None
    for candidate in mappings:
        if mapping_option_choices(candidate.parameters) != wanted_choices:
            continue
        members = (
            item for item in rows.mapping_nodes if item.mapping_id == candidate.id
        )
        actual = {
            (node.node_id, node.rank, node.role, node.endpoint_owner)
            for node in members
        }
        if actual == expected:
            mapping = candidate
            break
    if mapping is None:
        return _AssignmentState(
            current_state=ObservedAssignmentState.NOT_PLACED,
            mapping=None,
            installation=None,
            run=None,
        )
    installation = next(
        (
            candidate
            for candidate in rows.installations.get(
                (mapping.id, assignment.recipe_revision_id), ()
            )
            # An installation compiled for a port the platform no longer
            # assigns cannot launch; the load installs the recipe again.
            if installation_serves_authorised_ports(candidate)
        ),
        None,
    )
    if installation is None:
        return _AssignmentState(
            current_state=ObservedAssignmentState.PLACED,
            mapping=mapping,
            installation=None,
            run=None,
        )
    serving = serving_run(rows.runs, installation.id)
    if serving is None and _plan_is_unreadable(installation):
        # A stopped workload whose stored plan cannot be read has no usable
        # installation: count it as not installed so a fresh one is prepared.
        # A serving run keeps its unknown plan and is left alone.
        return _AssignmentState(
            current_state=ObservedAssignmentState.PLACED,
            mapping=mapping,
            installation=None,
            run=None,
        )
    install_members = tuple(
        item
        for item in rows.installation_nodes
        if item.installation_id == installation.id
    )
    exact_installed = (
        installation.state == InstallationState.INSTALLED
        and len(install_members) == len(expected)
        and {(node.node_id, node.rank, node.role) for node in install_members}
        == {(node.node_id, node.rank, node.role) for node in assignment.nodes}
        and all(rank_installed(node.state) for node in install_members)
        and (wanted is None or _runs_image(installation, wanted))
    )
    if not exact_installed:
        state: FleetProfileAssignmentState = (
            ObservedAssignmentState.INSTALLING
            if installation.state in IN_FLIGHT
            else ObservedAssignmentState.DEGRADED
        )
        return _AssignmentState(
            current_state=state,
            mapping=mapping,
            installation=installation,
            run=None,
        )
    run = serving
    if run is None:
        return _AssignmentState(
            current_state=ObservedAssignmentState.INSTALLED,
            mapping=mapping,
            installation=installation,
            run=None,
            installation_ready=True,
        )
    run_members = tuple(item for item in rows.run_nodes if item.run_id == run.id)
    live_run_node_ids = rows.live_node_ids & {item.node_id for item in run_members}
    healthy = (
        len(run_members) == len(expected)
        and live_run_node_ids == {node.node_id for node in run_members}
        and {(node.node_id, node.rank, node.role) for node in run_members}
        == {(node.node_id, node.rank, node.role) for node in assignment.nodes}
        and run_not_ready_for_profile(
            one_shot=_run_is_one_shot(session, run),
            state=run.state,
            route_state=run.route_state,
            rank_states=(node.state for node in run_members),
        )
        is None
    )
    return _AssignmentState(
        current_state=(
            ObservedAssignmentState.RUNNING
            if healthy
            else ObservedAssignmentState.DEGRADED
        ),
        mapping=mapping,
        installation=installation,
        run=run,
        installation_ready=True,
    )


def _installation_nodes(
    session: Session, installation_ids: Sequence[str]
) -> dict[str, tuple[InstallationNode, ...]]:
    grouped: dict[str, list[InstallationNode]] = {}
    if installation_ids:
        for node in session.scalars(
            select(InstallationNode).where(
                InstallationNode.installation_id.in_(installation_ids)
            )
        ):
            grouped.setdefault(node.installation_id, []).append(node)
    return {key: tuple(value) for key, value in grouped.items()}


def _run_nodes(session: Session, run_ids: Sequence[str]) -> dict[str, tuple[str, ...]]:
    grouped: dict[str, list[str]] = {}
    if run_ids:
        for node in session.scalars(select(RunNode).where(RunNode.run_id.in_(run_ids))):
            grouped.setdefault(node.run_id, []).append(node.node_id)
    return {key: tuple(value) for key, value in grouped.items()}


def _installation_node_ids(session: Session, installation_id: str) -> tuple[str, ...]:
    return tuple(
        node.node_id
        for node in session.scalars(
            select(InstallationNode).where(
                InstallationNode.installation_id == installation_id
            )
        )
    )


def serving_run(runs: Sequence[RecipeRun], installation_id: str) -> RecipeRun | None:
    """The run serving this assignment: the run of its installation.

    The one predicate for "this assignment's workload already runs". The planner,
    the endpoint projection and the plan's keep decision all read it. The route
    name is not part of it: a run of the same installation under another name
    is kept, and the profile admission renames it to the assignment's name.
    """
    return next((run for run in runs if run.installation_id == installation_id), None)

"""Control effects for Fleet profiles."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import (
    ProfileAction,
    ProfileChildPhase,
    ProfileInstallationPolicy,
    ProfileReasonSeverity,
)
from vonk_agent_protocol.reason_codes.profiles import ProfileReasonCode
from vonk_agent_protocol.state_machines import (
    DesiredAssignmentState,
    ObservedAssignmentState,
)
from vonk_control.fleet_profile_contract.assessment import FleetProfileReason
from vonk_control.fleet_profile_contract.definitions import FleetProfileAssignment
from vonk_control.fleet_profile_contract.effects import (
    FleetProfileEffects,
    FleetProfileInstallationEffect,
    FleetProfileRunEffect,
)
from vonk_control.fleet_profiles import states as fleet_profile_states
from vonk_control.fleet_profiles.assignment_assessment import (
    ImageBasis,
    _assignment_rows,
    _assignment_state,
    _installation_node_ids,
    _installation_nodes,
    _run_nodes,
)
from vonk_control.fleet_profiles.continuing_effects import (
    _continuing_effects,
    _pending_effects,
)
from vonk_control.fleet_profiles.contracts import _ProfileControlEffects
from vonk_control.fleet_profiles.dependencies import _ACTIVE_INSTALL_STATES
from vonk_control.fleet_profiles.persistence import (
    _persisted_profile_plan,
    _persisted_profile_progress,
    _persisted_profile_scope,
    _workload_intent_ordinal,
)
from vonk_control.gpu.clock import profile_gpu_clock_effects
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.evidence import Residue
from vonk_control.models.execution import (
    STOPPABLE_RUN_STATES,
    RecipeInstallation,
    RecipeRun,
)
from vonk_control.models.fleet import AgentNode, FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.models.mapping import ClusterMappingNode
from vonk_control.preparation_contract import RuntimeImageIdentity
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
)
from vonk_control.revision_images import installed_runtime_image
from vonk_control.run_switch_contract.requests import (
    RunSwitchProfileStopScope,
    SparkGroup,
    SparkGroupNode,
)
from vonk_control.runs.route_name import carries_alias
from vonk_control.strict_json import warn_unreadable_once


def switch_step_scope(
    changed_nodes: set[str], kept: Iterable[set[str]], target_nodes: set[str]
) -> set[str]:
    """The Sparks a profile switch step covers: the one scope rule.

    The step covers every Spark the plan changes and, whenever it shares a
    changed Spark, every Spark of a run or installation the plan keeps (within
    the profile's Sparks): a kept multi-Spark workload is part of the picture
    on every Spark it spans.  Everything downstream (the step's node ids, the
    child's assignments, the child's re-plan, admission's execution scope)
    reads this scope, so a re-plan never finds a kept workload crossing a
    boundary the planner itself drew.
    """

    scope = set(changed_nodes)
    if not scope:
        return scope
    kept_nodes = [nodes & target_nodes for nodes in kept]
    # Kept workloads can chain (one shares a Spark with the next); each pass
    # absorbs at least one more of them, or the scope is closed.
    for _ in kept_nodes:
        joining = [
            nodes for nodes in kept_nodes if nodes & scope and not nodes <= scope
        ]
        if not joining:
            break
        scope.update(*joining)
    return scope


def _settled_images(
    session: Session, assignments: tuple[FleetProfileAssignment, ...]
) -> dict[str, RuntimeImageIdentity]:
    """The images a repair holds: those of the assignments that need no repair.

    A repair restores what is loaded. Only a requested load moves a workload
    that serves to another image.
    """
    rows = _assignment_rows(session, assignments)
    images: dict[str, RuntimeImageIdentity] = {}
    for assignment in assignments:
        state = _assignment_state(
            session, assignment, image=ImageBasis.LOADED, rows=rows
        )
        if (
            state.installation is None
            or state.current_state != assignment.desired_state
        ):
            continue
        try:
            image = installed_runtime_image(state.installation)
        except RecipeExecutionContractError:
            image = None  # an unreadable plan names none; the workload is kept
        if image is not None:
            images[assignment.id] = image
    return images


def _control_effects(
    session: Session,
    resolved_assignments: tuple[FleetProfileAssignment, ...],
    target_nodes: set[str],
    installation_policy: str,
    *,
    expected_images: Mapping[str, RuntimeImageIdentity] | None,
    excluded_application_id: str | None = None,
) -> _ProfileControlEffects:
    """Reconcile SQL-owned effects without cache, planner or external work.

    ``expected_images`` are the exact images an accepted load or a repair holds
    its assignments to; one it does not name keeps what is loaded. ``None`` is a
    fresh review, which moves every assignment to its current image.
    """
    adopted = _continuing_effects(
        session,
        resolved_assignments,
        target_nodes,
        installation_policy,
        excluded_application_id=excluded_application_id,
    )
    adopted_nodes = {node_id for effect in adopted for node_id in effect.node_ids}
    adopted_assignments = {
        identifier for effect in adopted for identifier in effect.assignment_ids
    }
    assignment_rows = _assignment_rows(session, resolved_assignments)
    states = {
        assignment.id: _assignment_state(
            session,
            assignment,
            image=ImageBasis.FRESH
            if expected_images is None
            else expected_images.get(assignment.id, ImageBasis.LOADED),
            rows=assignment_rows,
        )
        for assignment in resolved_assignments
    }
    desired_installation_ids: set[str] = set()
    # The kept runs, each with the route name its assignment chose.
    desired_run_aliases: dict[str, str | None] = {}
    run_effects: list[FleetProfileRunEffect] = []
    installation_effects: list[FleetProfileInstallationEffect] = []
    reasons: list[FleetProfileReason] = []
    changed_nodes: set[str] = set()
    unavailable_assignment_ids: set[str] = set()
    adapter_switch_needed = False
    for assignment in resolved_assignments:
        state = states[assignment.id]
        unavailable_assignment_ids.update(
            (assignment.id,)
            if {node.node_id for node in assignment.nodes} - target_nodes
            else ()
        )
        if state.installation is not None:
            desired_installation_ids.add(state.installation.id)
            installation_effects.append(
                FleetProfileInstallationEffect(
                    installation_id=state.installation.id,
                    node_ids=list(
                        _installation_node_ids(session, state.installation.id)
                    ),
                    action=ProfileAction.KEEP.value,
                )
            )
        if (
            state.run is not None
            and assignment.desired_state == DesiredAssignmentState.RUNNING
            and state.current_state == ObservedAssignmentState.RUNNING
        ):
            desired_run_aliases[state.run.id] = assignment.alias
        if (
            state.current_state != assignment.desired_state
            and assignment.id not in adopted_assignments
        ):
            assignment_targets = {
                node.node_id for node in assignment.nodes
            } & target_nodes
            if assignment_targets:
                adapter_switch_needed = True
                changed_nodes.update(assignment_targets)

    # Every active run intersecting scope is reconciled to the desired
    # running set, independent of installation retention policy.  A
    # distributed run that crosses the boundary is a hard blocker: the
    # controller must never stop only the in-scope ranks.
    active_runs = tuple(
        session.scalars(
            select(RecipeRun)
            .where(RecipeRun.state.in_(STOPPABLE_RUN_STATES))
            .order_by(RecipeRun.created_at, RecipeRun.id)
        )
    )
    run_nodes = _run_nodes(session, [run.id for run in active_runs])
    if not resolved_assignments:
        # An empty assignment set is an explicit all-idle outcome.  If
        # the scope currently contains a run, route reconciliation
        # through the composite child so Run/Switch can stop the
        # complete distributed group exactly once.
        for run in active_runs:
            members = set(run_nodes.get(run.id, ()))
            members.update(_installation_node_ids(session, run.installation_id))
            if members & target_nodes:
                adapter_switch_needed = True
                changed_nodes.update(members & target_nodes)
        # A queued workload may not have created a Run yet.  An
        # explicit all-idle profile still has cancellation work in
        # that case; the adapter waits for issued cancellation receipts
        # before publishing its final no-workload receipt.
        for pending in session.scalars(
            select(Job).where(Job.state.in_(job_states.LIVE))
        ):
            if _workload_intent_ordinal(pending) is None:
                continue
            members = set(pending.targets)
            if not members & target_nodes:
                continue
            if not members <= target_nodes:
                reasons.append(
                    FleetProfileReason(
                        code=ProfileReasonCode.PENDING_CROSS_SCOPE,
                        detail="A pending workload crosses the selected idle scope.",
                        severity=ProfileReasonSeverity.ERROR.value,
                    )
                )
                continue
            adapter_switch_needed = True
            changed_nodes.update(members)
        for pending in session.scalars(
            select(FleetProfileApplication).where(
                FleetProfileApplication.state.in_(fleet_profile_states.LIVE),
            )
        ):
            if pending.id == excluded_application_id:
                continue
            if _persisted_profile_progress(pending).admission_pending:
                continue
            _pending_plan = _persisted_profile_plan(pending)
            if isinstance(_pending_plan, Residue):
                # The step list is unreadable, so the declared frozen
                # scope is the only durable authority left for which
                # nodes this order can still affect.  Never infer a
                # narrower cleanup scope from a damaged document.
                scope = _persisted_profile_scope(pending)
                if scope is None:
                    # An unreadable record never blocks new work.
                    warn_unreadable_once("profile application", pending.id)
                    continue
                members = set(scope)
            else:
                members = {
                    node_id for step in _pending_plan.steps for node_id in step.node_ids
                }
            if not members & target_nodes:
                # An unrelated damaged record must not veto a fresh
                # authorized profile; it stays queued for its own
                # worker to quarantine.
                continue
            if not members <= target_nodes:
                reasons.append(
                    FleetProfileReason(
                        code=ProfileReasonCode.PENDING_CROSS_SCOPE,
                        detail="A pending profile change crosses the selected idle scope.",
                        severity=ProfileReasonSeverity.ERROR.value,
                    )
                )
                continue
            adapter_switch_needed = True
            changed_nodes.update(members)
    for run in active_runs:
        members = set(run_nodes.get(run.id, ()))
        # Installation membership is the authoritative complete
        # placement even when a partial observation omitted a rank.
        members.update(_installation_node_ids(session, run.installation_id))
        intersection = members & target_nodes
        if not intersection:
            continue
        if members <= adopted_nodes:
            # The immutable borrowed plan owns transitional runs, including
            # its exact stops. This decision neither repeats nor cancels them.
            continue
        profile_stop_scope = None
        missing_members = members - target_nodes
        if missing_members:
            mapping_members = tuple(
                session.scalars(
                    select(ClusterMappingNode)
                    .where(ClusterMappingNode.mapping_id == run.mapping_id)
                    .order_by(ClusterMappingNode.rank, ClusterMappingNode.node_id)
                )
            )
            active_missing = tuple(
                session.scalars(
                    select(AgentNode).where(
                        AgentNode.node_id.in_(missing_members),
                        AgentNode.revoked_at.is_(None),
                    )
                )
            )
            if (
                not intersection
                or len(members) < 2
                or {node.node_id for node in mapping_members} != members
                or active_missing
            ):
                reasons.append(
                    FleetProfileReason(
                        code=ProfileReasonCode.DISTRIBUTED_CROSS_SCOPE,
                        detail=(
                            f"Running workload {run.alias} uses Sparks outside "
                            "the profile scope; review the complete distributed group."
                        ),
                        severity=ProfileReasonSeverity.ERROR.value,
                    )
                )
                continue
            original_group = SparkGroup(
                nodes=[
                    SparkGroupNode(
                        node_id=node.node_id,
                        rank=node.rank,
                        role=node.role,
                        endpoint_owner=node.endpoint_owner,
                    )
                    for node in mapping_members
                ]
            )
            profile_stop_scope = RunSwitchProfileStopScope(
                original_group=original_group,
                target_node_ids=sorted(intersection),
                missing_node_ids=sorted(missing_members),
            )
        kept = run.id in desired_run_aliases
        target_alias = desired_run_aliases.get(run.id) or run.alias
        run_effects.append(
            FleetProfileRunEffect(
                run_id=run.id,
                installation_id=run.installation_id,
                alias=target_alias,
                previous_alias=None if carries_alias(run, target_alias) else run.alias,
                node_ids=sorted(members),
                action=ProfileAction.KEEP.value
                if kept
                else ProfileChildPhase.STOP.value,
                profile_stop_scope=None if kept else profile_stop_scope,
            )
        )
        if run_effects[-1].action == ProfileChildPhase.STOP.value:
            adapter_switch_needed = True
            changed_nodes.update(intersection)

    if installation_policy == ProfileInstallationPolicy.EXACT.value and target_nodes:
        installations = tuple(
            session.scalars(
                select(RecipeInstallation)
                .where(RecipeInstallation.state.in_(_ACTIVE_INSTALL_STATES))
                .order_by(RecipeInstallation.created_at, RecipeInstallation.id)
            )
        )
        installation_nodes = _installation_nodes(
            session, [item.id for item in installations]
        )
        for installation in installations:
            nodes = installation_nodes.get(installation.id, ())
            node_ids = {node.node_id for node in nodes}
            if (
                not node_ids.intersection(target_nodes)
                or node_ids <= adopted_nodes
                or installation.id in desired_installation_ids
            ):
                continue
            if not node_ids <= target_nodes:
                reasons.append(
                    FleetProfileReason(
                        code=ProfileReasonCode.SHARED_INSTALLATION_SCOPE,
                        detail="Exact installation policy would affect a multi-Spark installation outside the profile scope.",
                        severity=ProfileReasonSeverity.ERROR.value,
                    )
                )
                continue
            # An all-idle exact profile still owns removal of scoped
            # stopped residue. Without a switch step the adapter never
            # receives this desired retention decision.
            adapter_switch_needed = True
            changed_nodes.update(node_ids)
            installation_effects.append(
                FleetProfileInstallationEffect(
                    installation_id=installation.id,
                    node_ids=sorted(node_ids),
                    action="remove",
                )
            )
            reasons.append(
                FleetProfileReason(
                    code=ProfileReasonCode.CLEANUP_DELEGATED,
                    detail=(
                        "Run/Switch removes installation "
                        f"{installation.id} under this profile's "
                        "retention policy."
                    )[:512],
                    severity=ProfileReasonSeverity.INFO.value,
                )
            )

    if adapter_switch_needed and active_runs:
        reasons.append(
            FleetProfileReason(
                code=ProfileReasonCode.INTERRUPTION_EXPECTED,
                detail=(
                    "The reviewed plan includes required runtime stops; "
                    "affected workloads may be unavailable until final starts complete."
                ),
                severity=ProfileReasonSeverity.WARNING.value,
            )
        )

    changed_nodes = switch_step_scope(
        changed_nodes,
        (
            set(effect.node_ids)
            for effect in (*run_effects, *installation_effects)
            if effect.action == ProfileAction.KEEP.value
        ),
        target_nodes,
    )

    clock_effects = profile_gpu_clock_effects(
        session, sorted(target_nodes), resolved_assignments
    )
    return _ProfileControlEffects(
        states=states,
        effects=FleetProfileEffects(
            gpu_clocks=clock_effects or None,
            runs=sorted(run_effects, key=lambda effect: effect.run_id),
            installations=sorted(
                installation_effects, key=lambda effect: effect.installation_id
            ),
            superseded=_pending_effects(
                session,
                changed_nodes,
                excluded_application_id=excluded_application_id,
            ),
            adopted=adopted,
        ),
        changed_nodes=changed_nodes,
        unavailable_assignment_ids=unavailable_assignment_ids,
        switch_needed=adapter_switch_needed,
        reasons=reasons,
    )

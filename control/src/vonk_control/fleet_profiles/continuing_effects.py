"""Continuing effects for Fleet profiles."""

from __future__ import annotations

from time import monotonic

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_words import (
    ProfileChildJobKind,
    ProfileChildPhase,
    ProfileProjectionKind,
)
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileAssignment
from vonk_control.fleet_profile_contract.effects import (
    FleetProfileAdoptedApplicationEffect,
    FleetProfileAdoptedStopEffect,
    FleetProfilePendingEffect,
    FleetProfileRunEffect,
)
from vonk_control.fleet_profile_contract.switch_state import (
    FleetProfileSwitchChildState,
)
from vonk_control.fleet_profile_contract.vocabulary import (
    profile_switch_child_request_key,
)
from vonk_control.fleet_profiles import states as fleet_profile_states
from vonk_control.fleet_profiles.contracts import FleetProfileConflict
from vonk_control.fleet_profiles.persistence import (
    _persisted_profile_plan,
    _persisted_profile_progress,
    _persisted_profile_scope,
    _workload_intent_ordinal,
)
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import RunSwitchJobPayload
from vonk_control.lifecycle.evidence import Residue
from vonk_control.models.execution import RecipeRun
from vonk_control.models.fleet import (
    AgentNode,
    FleetProfileApplication,
    FleetProfileSelection,
)
from vonk_control.models.jobs import Job
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.runs.states import STOPPABLE_RUN_STATES
from vonk_control.settings import DATABASE_WAIT_BUDGETS
from vonk_control.stored.rows import read_row_column


def _stop_binding_is_exact(
    session: Session,
    application: FleetProfileApplication,
    stop: FleetProfileAdoptedStopEffect,
) -> bool:
    progress = _persisted_profile_progress(application)
    document = progress.switch_adapter
    if document is None or stop.queue_index >= len(document.queue):
        return False
    item = document.queue[stop.queue_index]
    if (
        item.kind != ProfileChildPhase.STOP.value
        or item.id != stop.effect.run_id
        or item.profile_stop_scope != stop.effect.profile_stop_scope
    ):
        return False
    request_key = profile_switch_child_request_key(
        application.id, stop.queue_index, item.kind, item.id
    )
    if request_key != stop.request_key:
        return False
    record = next(
        (
            child
            for child in (*document.pending_children, *document.children)
            if child.queue_index == stop.queue_index
            and child.kind == ProfileChildPhase.STOP.value
            and (stop.operation_id in (child.operation_id, child.original_operation_id))
        ),
        None,
    )
    if record is None:
        return False
    job = session.get(Job, record.operation_id)
    if (
        job is None
        or job.kind != ProfileChildJobKind.STOP.value
        or job.request_id != request_key
        or not isinstance(job.payload, dict)  # pyright: ignore[reportUnnecessaryIsInstance]  # stored JSON may not have the shape its column type names
    ):
        return False
    payload = read_row_column(job, "payload")
    child_result = read_row_column(job, "result")
    if not isinstance(payload, RunSwitchJobPayload) or not isinstance(
        child_result, RunSwitchOperationResult
    ):
        return False
    child_plan = payload.plan
    return (
        child_plan.action == ProfileChildPhase.STOP.value
        and child_plan.run_id == stop.effect.run_id
        and child_plan.installation_id == stop.effect.installation_id
        and child_plan.profile_stop_scope == stop.effect.profile_stop_scope
        and sorted(node.node_id for node in child_plan.spark_group.nodes)
        == stop.effect.node_ids
        and sorted(job.targets) == stop.effect.node_ids
        and child_result.profile_application_id == application.id
        and child_result.workload_intent_ordinal == progress.workload_intent_ordinal
    )


def _adopted_application_scope(
    session: Session, application: FleetProfileApplication
) -> tuple[str, ...] | None:
    """Read continuing authority exclusively from the selected bound plan.

    Keeping the original executor is an effect of a newer accepted decision,
    never a second selected profile. Cancellation, altered identity and a
    missing member invalidate that effect instead of guessing ownership.
    """

    selection = session.get(FleetProfileSelection, 1)
    if (
        selection is None
        or selection.application_id is None
        or selection.application_id == application.id
    ):
        return None
    selected = session.get(FleetProfileApplication, selection.application_id)
    if selected is None or selected.selection_generation != selection.generation:
        return None
    selected_plan = _persisted_profile_plan(selected)
    original_plan = _persisted_profile_plan(application)
    original_progress = _persisted_profile_progress(application)
    selected_progress = _persisted_profile_progress(selected)
    if (
        isinstance(selected_plan, Residue)
        or isinstance(original_plan, Residue)
        or original_progress.cancellation is not None
        or selected_progress.cancellation is not None
        or selected_progress.intended_profile is None
        or original_progress.intended_profile is None
        or selected_progress.intended_profile.installation_policy
        != original_progress.intended_profile.installation_policy
    ):
        return None
    links = [
        item
        for item in selected_plan.effects.adopted
        if item.application_id == application.id
    ]
    if len(links) != 1:
        return None
    link = links[0]
    if (
        link.plan_digest != application.plan_digest
        or link.workload_intent_ordinal != original_progress.workload_intent_ordinal
    ):
        return None
    old = {item.id: item for item in original_progress.intended_profile.assignments}
    desired = {item.id: item for item in selected_progress.intended_profile.assignments}
    if any(
        identifier not in old or old[identifier] != desired.get(identifier)
        for identifier in link.assignment_ids
    ):
        return None
    scope = {
        node.node_id
        for identifier in link.assignment_ids
        for node in old[identifier].nodes
    }
    original_state = original_progress.switch_adapter
    desired_nodes = {
        node.node_id
        for item in selected_progress.intended_profile.assignments
        for node in item.nodes
    }
    for stop in link.stops:
        if not _stop_binding_is_exact(session, application, stop):
            return None
        if original_state is None or stop.queue_index >= len(original_state.queue):
            return None
        item = original_state.queue[stop.queue_index]
        if (
            item.kind != ProfileChildPhase.STOP.value
            or item.id != stop.effect.run_id
            or item.profile_stop_scope != stop.effect.profile_stop_scope
        ):
            return None
        if stop.request_key != profile_switch_child_request_key(
            application.id, stop.queue_index, item.kind, item.id
        ):
            return None
        if (
            stop.effect not in original_plan.effects.runs
            or set(stop.effect.node_ids) & desired_nodes
        ):
            return None
        records = (*original_state.pending_children, *original_state.children)
        if not any(
            child.queue_index == stop.queue_index
            and (stop.operation_id in (child.operation_id, child.original_operation_id))
            and child.kind == ProfileChildPhase.STOP.value
            for child in records
        ):
            return None
        scope.update(stop.effect.node_ids)
    if scope != set(link.node_ids):
        return None
    original_preparations = {
        item.assignment_id: item for item in original_plan.preparation_decisions
    }
    selected_preparations = {
        item.assignment_id: item for item in selected_plan.preparation_decisions
    }
    if any(
        original_preparations.get(identifier) != selected_preparations.get(identifier)
        for identifier in link.assignment_ids
    ):
        return None
    nodes = tuple(
        session.execute(
            select(AgentNode.node_id, AgentNode.workload_intent_ordinal)
            .where(AgentNode.node_id.in_(scope), AgentNode.revoked_at.is_(None))
            .order_by(AgentNode.node_id)
        )
    )
    if nodes != tuple(
        (node_id, link.workload_intent_ordinal) for node_id in link.node_ids
    ):
        return None
    return tuple(link.node_ids)


def _live_stop_run_ids(session: Session, runs: list[FleetProfileRunEffect]) -> set[str]:
    """Runs a Stop effect still has work on, by the run row's own state."""
    ids = [effect.run_id for effect in runs if effect.action == "stop"]
    if not ids:
        return set()
    return set(
        session.scalars(
            select(RecipeRun.id).where(
                RecipeRun.id.in_(ids), RecipeRun.state.in_(STOPPABLE_RUN_STATES)
            )
        )
    )


def _continuing_effects(
    session: Session,
    assignments: tuple[FleetProfileAssignment, ...],
    target_nodes: set[str],
    installation_policy: str,
    *,
    excluded_application_id: str | None = None,
) -> list[FleetProfileAdoptedApplicationEffect]:
    """Bind complete equivalent assignment scopes to their original owners."""
    desired = {item.id: item for item in assignments}
    effects: list[FleetProfileAdoptedApplicationEffect] = []
    owned_nodes: set[str] = set()
    for application in session.scalars(
        select(FleetProfileApplication)
        .where(FleetProfileApplication.state.in_(fleet_profile_states.LIVE))
        .order_by(FleetProfileApplication.created_at, FleetProfileApplication.id)
    ):
        if application.id == excluded_application_id:
            continue
        try:
            plan = _persisted_profile_plan(application)
            progress = _persisted_profile_progress(application)
        except FleetProfileConflict, ValidationError, TypeError, ValueError:
            continue
        if (
            isinstance(plan, Residue)
            or progress.admission_pending
            or progress.cancellation is not None
            or progress.intended_profile is None
            or progress.workload_intent_ordinal is None
        ):
            continue
        if not _application_is_current_selection(session, application, progress):
            continue
        if progress.intended_profile.installation_policy != installation_policy:
            continue
        if (
            not progress.switch_adapter
            and {item.id: item for item in progress.intended_profile.assignments}
            == desired
        ):
            # An explicit repeat of the entire same profile remains a new
            # request. Continuity only preserves independent unchanged work
            # while the newer decision changes another assignment.
            continue
        effect_nodes = {node_id for step in plan.steps for node_id in step.node_ids}
        existing_adopted_scope = _adopted_application_scope(session, application)
        if existing_adopted_scope:
            effect_nodes &= set(existing_adopted_scope)
        repeating_assignments = {
            item.id: item for item in progress.intended_profile.assignments
        } == desired
        equivalent = [
            item
            for item in progress.intended_profile.assignments
            if not repeating_assignments
            and item == desired.get(item.id)
            and {node.node_id for node in item.nodes} <= target_nodes
            and {node.node_id for node in item.nodes} <= effect_nodes
        ]
        scope = {node.node_id for item in equivalent for node in item.nodes}
        # Stop/removal effects remain topology-atomic too. A cross-boundary
        # effect cannot be borrowed merely because one rank is unchanged.
        # A stop whose run already left the stoppable states has no work left.
        live_stops = _live_stop_run_ids(session, plan.effects.runs)
        live_runs = [
            effect
            for effect in plan.effects.runs
            if effect.action != "stop" or effect.run_id in live_stops
        ]
        for effect in (*live_runs, *plan.effects.installations):
            members = set(effect.node_ids)
            if members & scope and not members <= scope:
                scope -= members
        equivalent = [
            item
            for item in equivalent
            if {node.node_id for node in item.nodes} <= scope
        ]
        scope = {node.node_id for item in equivalent for node in item.nodes}
        stops: list[FleetProfileAdoptedStopEffect] = []
        document = progress.switch_adapter
        desired_nodes = {node.node_id for item in assignments for node in item.nodes}
        if document is not None:
            for child in (*document.pending_children, *document.children):
                if child.kind != ProfileChildPhase.STOP.value:
                    continue
                item = document.queue[child.queue_index]
                effect = next(
                    (
                        effect
                        for effect in plan.effects.runs
                        if effect.action == ProfileChildPhase.STOP.value
                        and effect.run_id == item.id
                    ),
                    None,
                )
                if effect is None or effect.profile_stop_scope is not None:
                    # A removed-rank gang still binds its original complete
                    # topology; membership reconciliation owns that cleanup.
                    continue
                members = set(effect.node_ids)
                if (
                    members & desired_nodes
                    or not members <= target_nodes
                    or not members <= effect_nodes
                ):
                    continue
                if (
                    isinstance(child, FleetProfileSwitchChildState)
                    and child.state != LifecycleState.SUCCEEDED.value
                ):
                    continue
                binding = FleetProfileAdoptedStopEffect(
                    effect=effect,
                    queue_index=child.queue_index,
                    operation_id=child.original_operation_id or child.operation_id,
                    request_key=profile_switch_child_request_key(
                        application.id, child.queue_index, item.kind, item.id
                    ),
                )
                if not _stop_binding_is_exact(session, application, binding):
                    continue
                stops.append(binding)
                scope.update(members)
        # A continuing executor carries on with all its work on the Sparks
        # it keeps; its other placements there are not this decision's.
        superseded = {
            node.node_id
            for item in progress.intended_profile.assignments
            if item not in equivalent
            for node in item.nodes
        }
        # Nor does it take on this decision's other placements there:
        # nothing would start them, and the load would end with them idle.
        placed = {
            node.node_id
            for item in assignments
            if item not in equivalent
            for node in item.nodes
        }
        if not scope or scope & (owned_nodes | superseded | placed):
            continue
        nodes = tuple(
            session.execute(
                select(AgentNode.node_id, AgentNode.workload_intent_ordinal)
                .where(AgentNode.node_id.in_(scope), AgentNode.revoked_at.is_(None))
                .order_by(AgentNode.node_id)
            )
        )
        if nodes != tuple(
            (node_id, progress.workload_intent_ordinal) for node_id in sorted(scope)
        ):
            continue
        effects.append(
            FleetProfileAdoptedApplicationEffect(
                application_id=application.id,
                plan_digest=application.plan_digest,
                workload_intent_ordinal=progress.workload_intent_ordinal,
                node_ids=sorted(scope),
                assignment_ids=sorted(item.id for item in equivalent),
                stops=sorted(stops, key=lambda stop: stop.queue_index),
            )
        )
        owned_nodes.update(scope)
    return sorted(effects, key=lambda item: item.application_id)


def _pending_effects(
    session: Session,
    changed_nodes: set[str],
    *,
    excluded_application_id: str | None = None,
) -> list[FleetProfilePendingEffect]:
    """Identify older orders whose effects the new decision supersedes."""
    effects: list[FleetProfilePendingEffect] = []
    if not changed_nodes:
        return effects
    for pending in session.scalars(select(Job).where(Job.state.in_(job_states.LIVE))):
        if _workload_intent_ordinal(pending) is None:
            continue
        members = set(pending.targets)
        if members & changed_nodes:
            effects.append(
                FleetProfilePendingEffect(
                    kind=ProfileProjectionKind.JOB.value,
                    id=pending.id,
                    node_ids=sorted(members),
                )
            )
    for pending in session.scalars(
        select(FleetProfileApplication).where(
            FleetProfileApplication.state.in_(fleet_profile_states.LIVE),
        )
    ):
        if pending.id == excluded_application_id:
            continue
        # A parked receipt is not accepted selection authority, but a
        # fresh reviewed load still needs to show that accepting it
        # will retire the older overlapping receipt.
        plan = _persisted_profile_plan(pending)
        if isinstance(plan, Residue):
            # A damaged order retains only its readable frozen authority.
            # Preview's existing blocker handles an unreadable scope.
            members = set(_persisted_profile_scope(pending) or ())
        else:
            members = {node_id for step in plan.steps for node_id in step.node_ids}
        if members & changed_nodes:
            effects.append(
                FleetProfilePendingEffect(
                    kind=ProfileProjectionKind.APPLICATION.value,
                    id=pending.id,
                    node_ids=sorted(members),
                )
            )
    return sorted(effects, key=lambda effect: (effect.kind, effect.id))


def _application_is_current_selection(
    session: Session,
    application: FleetProfileApplication,
    progress: FleetProfileApplicationProgress | None = None,
) -> bool:

    if progress is None:
        progress = _persisted_profile_progress(application)
    if _adopted_application_scope(session, application):
        return True
    generation = application.selection_generation
    selection = session.get(FleetProfileSelection, 1)
    if selection is None:
        return False
    accepted_intent = progress.intended_profile
    if accepted_intent is None:
        return False
    seen: set[str] = set()
    current = application
    current_progress = progress
    deadline = monotonic() + DATABASE_WAIT_BUDGETS.statement_timeout_ms / 1000
    while monotonic() < deadline:
        if current.id in seen:
            return False
        seen.add(current.id)
        current_intent = current_progress.intended_profile
        if current_intent is None or current_intent != accepted_intent:
            return False
        generation = current.selection_generation
        if generation is not None:
            return bool(
                selection.generation == generation
                and selection.application_id == current.id
                and selection.profile_id == current.profile_id
                and current.profile_id == application.profile_id
            )
        retry_parent_id = current_progress.retry_of_application_id
        if retry_parent_id is None:
            return False
        current = session.get(FleetProfileApplication, retry_parent_id)
        if current is None:
            return False
        try:
            current_progress = _persisted_profile_progress(current)
        except FleetProfileConflict:
            return False
    return False


def _superseding_intent(
    session: Session,
    row: FleetProfileApplication,
    progress: FleetProfileApplicationProgress,
) -> bool:
    """Fence unissued profile effects after a newer authorized intent."""

    intended = progress.intended_profile
    if intended is None:
        return False
    selection = session.get(FleetProfileSelection, 1)
    if (
        row.selection_generation is not None
        and selection is not None
        and selection.generation > row.selection_generation
        and not _application_is_current_selection(session, row, progress)
    ):
        return True
    plan = _persisted_profile_plan(row)
    if isinstance(plan, Residue):
        return False
    adopted_scope = _adopted_application_scope(session, row)
    scope = (
        set(adopted_scope)
        if adopted_scope is not None
        else {node_id for step in plan.steps for node_id in step.node_ids}
    )
    if not scope:
        return False
    ordinal = progress.workload_intent_ordinal
    if ordinal is None:
        return False
    nodes = list(session.scalars(select(AgentNode).where(AgentNode.node_id.in_(scope))))
    return any(node.workload_intent_ordinal > ordinal for node in nodes)

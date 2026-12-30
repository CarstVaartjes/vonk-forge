"""Action plans for digest-bound recipe operations."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.state_machines import (
    InstallationNodeState,
    InstallationState,
    ReservationState,
)
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    retire_as_unknown,
)
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
    RunNode,
)
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.optimistic import bounded_lock_wait
from vonk_control.recipe_operations.constants import (
    _MAX_ACTION_NODES,
    _MAX_ACTIVE_RUNS,
    _MEMORY_RESERVATION_KINDS,
)
from vonk_control.recipe_operations.errors import RecipeRequestInvalid, RecipeRetryLater
from vonk_control.recipe_operations.impact_plans import (
    StopNodeImpact,
    StopPlan,
    UninstallActiveRun,
    UninstallNodeImpact,
    UninstallPlan,
    stop_plan,
    uninstall_plan,
)
from vonk_control.recipe_operations.intent import _active_owned_workload_jobs
from vonk_control.recipe_operations.observation_helpers import _active_recipe_revision
from vonk_control.recipe_operations.optimistic_writes import is_optimistic_conflict
from vonk_control.recipe_operations.progress import (
    _lower_hex_digest,
    _primary_model_identity,
    _recipe_model_identities,
)
from vonk_control.recipe_operations.rank_authority import (
    _installation_accepted_ranks,
    _uninstall_recipe,
)
from vonk_control.runs.states import stop_accepts
from vonk_control.stored.rows import read_row_column

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


class ActionPlansMixin:
    def _stop_plan_in_session(
        self,
        session: Session,
        run_id: str,
        *,
        lock: bool,
        profile_target_node_ids: Sequence[str] | None = None,
        reviewed_route_state: str | None = None,
    ) -> StopPlan:
        # Stop fences the run row through its optimistic version, then locks
        # the installation: the old run lock was a blocker for concurrent run
        # writers. Every Stop path (service acceptance, the one-shot JobRun
        # Stop, the dispatch after acceptance) and uninstall convert admission
        # contention into RunAdmissionBusy; each caller retries or defers it.
        # The recovery Stop runs inside transition() and re-plans on its own.
        run_statement = select(RecipeRun).where(RecipeRun.id == run_id)
        run = session.scalar(run_statement)
        if run is None:
            raise RecipeRequestInvalid("recipe run does not exist")
        if lock:
            try:
                run.version += 1
                with bounded_lock_wait(session):
                    session.flush()
            except (StaleDataError, OperationalError) as error:
                if not is_optimistic_conflict(error):
                    raise
                raise RecipeRetryLater(
                    "recipe run changed while planning its stop",
                    reason=WaitReason.SCOPE_CHANGED,
                ) from error
        installation_statement = select(RecipeInstallation).where(
            RecipeInstallation.id == run.installation_id
        )
        if lock:
            installation_statement = installation_statement.with_for_update(
                of=RecipeInstallation
            )
        installation = session.scalar(installation_statement)
        if installation is None:
            raise RecipeRequestInvalid("recipe installation does not exist")

        # The Stop plan names the recipe revision by id and needs no more: the run
        # is stopped from its own durable Start authority, so a revision the
        # catalog can no longer serve never blocks the Stop, and neither does a
        # transaction holding its row (the plan neither reads nor locks it).
        recipe_revision_id = installation.recipe_revision_id

        node_statement = (
            select(RunNode)
            .where(RunNode.run_id == run_id)
            .order_by(RunNode.rank, RunNode.node_id)
            .limit(_MAX_ACTION_NODES + 1)
        )
        if lock:
            node_statement = node_statement.with_for_update(of=RunNode)
        all_nodes = tuple(session.scalars(node_statement))
        nodes = all_nodes[:_MAX_ACTION_NODES]

        reservation_statement = (
            select(ResourceReservation)
            .where(
                ResourceReservation.owner_kind == "run",
                ResourceReservation.owner_id == run_id,
                ResourceReservation.kind.in_(_MEMORY_RESERVATION_KINDS),
                ResourceReservation.state == ReservationState.ACTIVE,
            )
            .order_by(
                ResourceReservation.node_id,
                ResourceReservation.kind,
                ResourceReservation.resource_key,
                ResourceReservation.id,
            )
        )
        if lock:
            reservation_statement = reservation_statement.with_for_update(
                of=ResourceReservation
            )
        reservations = tuple(session.scalars(reservation_statement))
        active_by_node = {node.node_id: 0 for node in nodes}
        for reservation in reservations:
            if reservation.node_id in active_by_node:
                active_by_node[reservation.node_id] += reservation.amount_bytes

        full_node_ids = {node.node_id for node in nodes}
        target_node_ids = tuple(
            sorted(
                profile_target_node_ids
                if profile_target_node_ids is not None
                else full_node_ids
            )
        )
        missing_node_ids = tuple(sorted(full_node_ids - set(target_node_ids)))
        profile_scope_exact = profile_target_node_ids is None or (
            len(target_node_ids) == len(set(target_node_ids))
            and bool(target_node_ids)
            and set(target_node_ids) <= full_node_ids
        )
        if profile_target_node_ids is not None and profile_scope_exact:
            target_rows = tuple(
                session.scalars(
                    select(AgentNode)
                    .where(
                        AgentNode.node_id.in_(target_node_ids),
                        AgentNode.revoked_at.is_(None),
                    )
                    .order_by(AgentNode.node_id)
                    .with_for_update(of=AgentNode)
                    if lock
                    else select(AgentNode)
                    .where(
                        AgentNode.node_id.in_(target_node_ids),
                        AgentNode.revoked_at.is_(None),
                    )
                    .order_by(AgentNode.node_id)
                )
            )
            removed_active_rows = tuple(
                session.scalars(
                    select(AgentNode.node_id).where(
                        AgentNode.node_id.in_(missing_node_ids),
                        AgentNode.revoked_at.is_(None),
                    )
                )
            )
            profile_scope_exact = (
                tuple(row.node_id for row in target_rows) == target_node_ids
                and not removed_active_rows
                and len(full_node_ids) >= 2
                and bool(missing_node_ids)
            )

        # The run's own ranks are what a Stop stops: whether its stored plan
        # still agrees with them is bookkeeping and never blocks it.
        actual_identity = {(node.node_id, node.rank, node.role) for node in nodes}
        immutable_membership_exact = (
            len(all_nodes) <= _MAX_ACTION_NODES
            and len(actual_identity) == len(nodes)
            and profile_scope_exact
        )
        reservation_facts = tuple(
            {
                "id": reservation.id,
                "node_id": reservation.node_id,
                "kind": reservation.kind,
                "resource_key": reservation.resource_key,
                "amount_bytes": reservation.amount_bytes,
                "plan_digest": reservation.plan_digest,
                "state": reservation.state,
            }
            for reservation in reservations
        )
        return stop_plan(
            run_id=run.id,
            installation_id=run.installation_id,
            recipe_revision_id=recipe_revision_id,
            alias=run.alias,
            run_state=run.state,
            route_state=run.route_state
            if reviewed_route_state is None
            else reviewed_route_state,
            route_generation=run.route_generation,
            route_digest=run.route_digest,
            authority_digest=run.plan_digest,
            nodes=tuple(
                StopNodeImpact(
                    node_id=node.node_id,
                    rank=node.rank,
                    role=node.role,
                    state=node.state,
                    reserved_memory_bytes=node.reserved_memory_bytes,
                    active_memory_reservation_bytes=active_by_node[node.node_id],
                )
                for node in nodes
            ),
            target_node_ids=target_node_ids,
            missing_node_ids=missing_node_ids,
            immutable_membership_exact=immutable_membership_exact,
            reservation_facts=reservation_facts,
        )

    def _uninstall_plan_in_session(
        self,
        session: Session,
        installation_id: str,
        *,
        lock: bool,
        also_removing: Collection[str] = (),
        preserve_model_files: bool = False,
    ) -> UninstallPlan:
        service = typing_cast("RecipeOperationService", self)
        installation_statement = select(RecipeInstallation).where(
            RecipeInstallation.id == installation_id
        )
        if lock:
            installation_statement = installation_statement.with_for_update(
                of=RecipeInstallation
            )
        installation = session.scalar(installation_statement)
        if installation is None:
            raise RecipeRequestInvalid("recipe installation does not exist")

        revision = _uninstall_recipe(session, installation, lock=lock)
        if revision is None:
            raise RecipeRetryLater(
                "recipe revision authority is unavailable",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            )
        node_statement = (
            select(InstallationNode)
            .where(InstallationNode.installation_id == installation_id)
            .order_by(InstallationNode.rank, InstallationNode.node_id)
            .limit(_MAX_ACTION_NODES + 1)
        )
        if lock:
            node_statement = node_statement.with_for_update(of=InstallationNode)
        all_nodes = tuple(session.scalars(node_statement))
        nodes = all_nodes[:_MAX_ACTION_NODES]

        active_count = int(
            session.scalar(
                select(func.count(RecipeRun.id)).where(
                    RecipeRun.installation_id == installation_id,
                    stop_accepts(RecipeRun.state),
                )
            )
            or 0
        )
        active_statement = (
            select(RecipeRun)
            .where(
                RecipeRun.installation_id == installation_id,
                stop_accepts(RecipeRun.state),
            )
            .order_by(RecipeRun.id)
            .limit(_MAX_ACTIVE_RUNS)
        )
        active_runs = tuple(session.scalars(active_statement))

        operation_statement = (
            select(Job)
            .where(
                Job.kind.in_(
                    (
                        WireAgentOperation.RECIPE_UNINSTALL.value,
                        WireAgentOperation.RECIPE_RECONCILE.value,
                    )
                ),
                Job.state.in_(job_states.LIVE),
                Job.owner_id == installation_id,
            )
            .order_by(Job.id)
            .limit(1)
        )
        active_operation = session.scalar(operation_statement) is not None
        if active_operation:
            active_reconciliation = session.scalar(
                select(Job.id)
                .where(
                    Job.kind == WireAgentOperation.RECIPE_RECONCILE.value,
                    Job.state.in_(job_states.LIVE),
                    Job.owner_id == installation_id,
                )
                .limit(1)
            )
            active_uninstalls = _active_owned_workload_jobs(
                session, WireAgentOperation.RECIPE_UNINSTALL.value, installation_id
            )
            scope = tuple(sorted(node.node_id for node in nodes))
            if (
                active_reconciliation is None
                and active_uninstalls
                and all(
                    tuple(sorted(job.targets)) == scope for job in active_uninstalls
                )
            ):
                active_operation = False

        actual_identity = {(node.node_id, node.rank, node.role) for node in nodes}
        accepted = _installation_accepted_ranks(session, installation, revision)
        accepted_ranks, accepted_exact = (
            (frozenset[tuple[str, int, str]](), False)
            if isinstance(accepted, Residue)
            else accepted
        )
        immutable_membership_exact = (
            len(all_nodes) <= _MAX_ACTION_NODES
            and accepted_exact
            and accepted_ranks == actual_identity  # pyright: ignore[reportUnnecessaryComparison]  # a set and a frozenset compare equal by content
            and len(actual_identity) == len(nodes)
        )
        # The model that was installed is the installation row's own record; the
        # recipe document names it too.  When they disagree or the document names
        # none, the installed model wins: cleanup never removes a model it cannot
        # prove unused, and an unproven identity keeps the model.
        document_model = _primary_model_identity(revision.document)
        model_content_sha256, model_title = document_model or (
            installation.model_content_sha256 or "",
            "",
        )
        if installation.model_content_sha256 not in {None, model_content_sha256}:
            retire_as_unknown(
                "recipe.installation-model",
                installation.id,
                BookkeepingReason.EVIDENCE_MISMATCH,
                "installation model differs from its recipe revision",
            )
            model_content_sha256 = installation.model_content_sha256 or ""
            model_title = model_title or model_content_sha256[:12]
        model_title = model_title or model_content_sha256[:12] or "unknown model"
        node_ids = {node.node_id for node in nodes}
        if _lower_hex_digest(model_content_sha256):
            dependent_recipe_ids_by_node = service._model_dependents_on_nodes(
                session,
                model_content_sha256,
                installation.model_artifact_set_sha256,
                node_ids,
                exclude_installation_ids={installation.id, *also_removing},
                lock=lock,
            )
        else:
            # No provable model identity: every node keeps its model.
            retire_as_unknown(
                "recipe.installation-model",
                installation.id,
                BookkeepingReason.PERSISTED_STATE_DAMAGED,
                "no provable model identity; the model is kept",
            )
            dependent_recipe_ids_by_node = dict.fromkeys(
                sorted(node_ids), (revision.document_id,)
            )
        return uninstall_plan(
            installation_id=installation.id,
            recipe_id=revision.document_id,
            recipe_revision_id=revision.id,
            recipe_content_sha256=revision.content_digest,
            recipe_content=revision.document,
            original_plan_digest=installation.plan_digest,
            installation_state=installation.state,
            nodes=tuple(
                UninstallNodeImpact(
                    node_id=node.node_id,
                    rank=node.rank,
                    role=node.role,
                    state=node.state,
                    # Failed or partial ranks have no trustworthy byte count;
                    # a planned rank's count proves it never installed.
                    installed_bytes=(
                        node.installed_bytes
                        if node.state
                        in {
                            InstallationNodeState.INSTALLED,
                            InstallationNodeState.PLANNED,
                        }
                        else None
                    ),
                )
                for node in nodes
            ),
            immutable_membership_exact=immutable_membership_exact,
            active_runs=tuple(
                UninstallActiveRun(
                    run_id=run.id,
                    alias=run.alias,
                    state=run.state,
                    route_state=run.route_state,
                )
                for run in active_runs
            ),
            active_run_count=active_count,
            active_runs_truncated=active_count > _MAX_ACTIVE_RUNS,
            active_operation=active_operation,
            model_content_sha256=model_content_sha256,
            model_title=model_title,
            dependent_recipe_ids_by_node=dependent_recipe_ids_by_node,
            preserve_model_files=preserve_model_files,
        )

    def _model_dependents_on_nodes(
        self,
        session: Session,
        model_content_sha256: str,
        model_artifact_set_sha256: str | None,
        node_ids: set[str],
        *,
        exclude_installation_ids: Collection[str],
        lock: bool,
    ) -> dict[str, tuple[str, ...]]:
        """Recipes on ``node_ids`` that still need the model, by node.

        Only installations with a live rank on these nodes can keep the model
        there, so the read starts from those nodes: what other Sparks hold never
        costs anything here (audit A6). An installation that runs the same model
        set needs its files whatever Model digest it was made for (a release
        re-digests a Model over the same files).
        """
        dependent_recipe_ids: dict[str, set[str]] = {
            node_id: set() for node_id in node_ids
        }
        if not node_ids:
            return {}
        statement = (
            select(
                RecipeInstallation.id,
                RecipeInstallation.recipe_revision_id,
                RecipeInstallation.model_content_sha256,
                RecipeInstallation.model_artifact_set_sha256,
                InstallationNode.node_id,
            )
            .join(
                InstallationNode,
                InstallationNode.installation_id == RecipeInstallation.id,
            )
            .where(
                InstallationNode.node_id.in_(sorted(node_ids)),
                InstallationNode.state != InstallationNodeState.UNINSTALLED,
                RecipeInstallation.state != InstallationState.UNINSTALLED,
            )
            .order_by(RecipeInstallation.id, InstallationNode.node_id)
        )
        if exclude_installation_ids:
            statement = statement.where(
                RecipeInstallation.id.not_in(tuple(exclude_installation_ids))
            )
        if lock:
            statement = statement.with_for_update(of=RecipeInstallation)
        memberships: dict[str, set[str]] = {}
        candidates: dict[str, tuple[str, str | None, str | None]] = {}
        for installation_id, revision_id, model, model_set, node_id in session.execute(
            statement
        ):
            memberships.setdefault(installation_id, set()).add(node_id)
            candidates[installation_id] = (revision_id, model, model_set)
        # One recipe revision's needs are read once, however many of the
        # installations on these nodes use it.
        needs = {
            revision_id: _recipe_needs(session, revision_id)
            for revision_id in sorted({item[0] for item in candidates.values()})
        }
        for installation_id, (
            revision_id,
            installed_model,
            installed_set,
        ) in candidates.items():
            recipe_id, needed = needs[revision_id]
            # What this installation needs is known from its recipe revision and
            # from the model its own row records.  Whatever cannot be proven
            # unused is a dependent: a model is never removed on a guess.
            if (
                needed is None
                or model_content_sha256 in needed
                or installed_model == model_content_sha256
                or (
                    model_artifact_set_sha256 is not None
                    and installed_set == model_artifact_set_sha256
                )
            ):
                for node_id in memberships[installation_id]:
                    dependent_recipe_ids[node_id].add(recipe_id)
        return {
            node_id: tuple(sorted(recipe_ids))
            for node_id, recipe_ids in sorted(dependent_recipe_ids.items())
        }


def _recipe_needs(
    session: Session, revision_id: str
) -> tuple[str, frozenset[str] | None]:
    """A recipe revision's recipe id and every model it needs.

    The needed models are ``None`` when the active revision or its model
    closure cannot be read: the caller then keeps the model.
    """
    revision = _active_recipe_revision(session, revision_id)
    if revision is None:
        return revision_id, None
    document = read_row_column(revision, "document")
    identities = (
        _recipe_model_identities(session, document)
        if _primary_model_identity(document) is not None
        else None
    )
    return (
        revision.document_id,
        None if identities is None else frozenset(digest for digest, _ in identities),
    )

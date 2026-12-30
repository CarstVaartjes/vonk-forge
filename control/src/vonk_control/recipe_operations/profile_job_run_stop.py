"""Profile job run stop for digest-bound recipe operations."""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Generator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.agent_words import ProfileChildJobKind, ProfileChildPhase
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.runs import SupersedeCode
from vonk_agent_protocol.recipe_jobs import RecipeJobRunRequest
from vonk_agent_protocol.recipe_operations import RecipeStopPayload
from vonk_agent_protocol.state_machines import RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control import agent_operation_states
from vonk_control.admission_locking import is_admission_contention
from vonk_control.agent_jobs.retry import superseded_cancellation_deadline
from vonk_control.agent_operation_facts import attempt_is_live
from vonk_control.artifact_jobs import states as artifact_job_states
from vonk_control.artifact_jobs.evidence import ArtifactJobResultEvidence
from vonk_control.categorized_errors import InvalidValue
from vonk_control.fleet_profiles.persistence import _persisted_profile_progress
from vonk_control.fleet_profiles.stop_authority import (
    issued_order_link,
    validate_profile_jobrun_stop_target,
    validate_profile_stop_owner,
)
from vonk_control.fleet_profiles.stop_contract import (
    ProfileJobRunStopAuthorization,
    ProfileJobRunStopJob,
    ProfileJobRunStopTarget,
    ProfileStopAuthorityError,
)
from vonk_control.jobs.documents import RunSwitchJobPayload, controller_recipe_document
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.artifact_job import ArtifactJobAdapter
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    retire_as_unknown,
)
from vonk_control.lifecycle.types import CancelRequested, Effect, Outcome, Reported
from vonk_control.models.execution import (
    ArtifactJob,
    RecipeInstallation,
    RecipeRun,
    RunNode,
)
from vonk_control.models.fleet import FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.optimistic import optimistic_lock_timeout
from vonk_control.recipe_operations.errors import (
    RecipeArtifactJobCancellationPending,
    RecipeOperationContended,
    RecipeRequestInvalid,
    RecipeRetryLater,
)
from vonk_control.recipe_operations.progress import _parent_identity
from vonk_control.recipe_operations.stop_payloads import stop_payload_from_job_run
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.runs.states import transition_run
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import read_stored_model

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


@contextmanager
def _stop_contention_boundary(session: Session) -> Generator[None]:
    """Bound every row-lock wait in this Stop and map contention to a retry."""

    optimistic_lock_timeout(session)
    try:
        yield
    except StaleDataError as error:
        raise RecipeOperationContended(
            "profile JobRun Stop changed concurrently; retry later"
        ) from error
    except OperationalError as error:
        if not is_admission_contention(error):
            raise
        raise RecipeOperationContended(
            "profile JobRun Stop is waiting for a held owner row; retry later"
        ) from error


def _jobrun_effect_may_remain(
    adapter: ArtifactJobAdapter, artifact: ArtifactJob
) -> bool:
    """Whether an artifact job's runtime may still be on its Spark.

    An issued job may be running; a damaged receipt, or one that says its job
    scope may remain, is uncertainty about the physical effect, never an empty
    receipt. A job that ended with its receipt left nothing to stop. A job whose
    link names no issued order is read through the order issued for it.
    """

    issued = _issued_orders_off_link(adapter.session, artifact)
    if len(issued) > 1:
        return True
    # A job on several Sparks has one order per rank: any rank still live may
    # hold its Spark, whichever rank owns the job.
    if artifact.operation_id is not None and (
        adapter.session.scalar(
            select(AgentOperation.id)
            .where(
                AgentOperation.parent_job_id == artifact.operation_id,
                AgentOperation.current_attempt > 0,
                AgentOperation.state.in_(agent_operation_states.LIVE),
            )
            .limit(1)
        )
        is not None
    ):
        return True
    if issued:
        session = adapter.session
        effect = adapter.lifecycle(
            artifact,
            session.get(Job, issued[0].parent_job_id),
            issued[0],
            AgentOperationAdapter.attempt_of(session, issued[0]),
            adapter.now(),
        ).effect
    else:
        effect = adapter.adopt(artifact).effect
    evidence = read_row_column(artifact, "result_evidence")
    return (
        effect in {Effect.ISSUED, Effect.UNKNOWN}
        or isinstance(evidence, Residue)
        or (
            isinstance(evidence, ArtifactJobResultEvidence)
            and evidence.active_scope_may_remain is True
        )
    )


def _issued_orders_off_link(
    session: Session, artifact: ArtifactJob
) -> tuple[AgentOperation, ...]:
    """The issued orders of a submitted job whose link names none issued.

    Each order names its owner. A job being prepared was never handed an
    order, so none is looked up.
    """

    if (
        issued_order_link(session, artifact) is not None
        or artifact_job_states.preparation_of(artifact) is not None
    ):
        return ()
    orders = select(Job.id).where(Job.owner_id == artifact.id)
    return tuple(
        session.scalars(
            select(AgentOperation)
            .where(
                AgentOperation.parent_job_id.in_(orders),
                AgentOperation.current_attempt > 0,
            )
            .order_by(AgentOperation.id)
            .with_for_update(of=AgentOperation)
        )
    )


def _exact_jobrun_sources(
    session: Session,
    artifact: ArtifactJob,
    frozen: Sequence[ProfileJobRunStopTarget],
    target_node_ids: Collection[str],
) -> list[AgentOperation] | None:
    """The orders an exact Stop of this job is built from, by their own identity.

    A Stop accepted earlier keeps the orders it froze; otherwise they are the
    job's one order, or its issued orders beside siblings no Spark was handed
    (a job on several Sparks has one per rank). A job whose link names no
    issued order is read through the orders issued for it. ``None`` retires
    the job as unknown: nothing of it was issued, so nothing can remain, and a
    re-plan reads the same rows. Issued orders that no exact Stop can reach
    hold the Stop: nothing is stopped on a guess. A rank on a Spark outside
    the Stop's scope (a missing node) never holds the others: its Spark's own
    reconcile removes what it left.
    """
    off_link = _issued_orders_off_link(session, artifact)
    if artifact.operation_id is None or off_link:
        issued = list(off_link)
        candidates = list(issued)
    else:
        children = tuple(
            session.scalars(
                select(AgentOperation)
                .where(AgentOperation.parent_job_id == artifact.operation_id)
                .order_by(AgentOperation.id)
                .with_for_update(of=AgentOperation)
            )
        )
        issued = [child for child in children if child.current_attempt > 0]
        candidates = list(children) if len(children) == 1 else issued
    if frozen:
        held = [
            session.get(
                AgentOperation, target.source_operation_id, with_for_update=True
            )
            for target in frozen
        ]
        candidates = [order for order in held if order is not None]
        issued += [child for child in candidates if child.current_attempt > 0]
    reachable = [child for child in candidates if child.node_id in target_node_ids]
    # One order per Spark: two on the same Spark do not say which container is
    # the job's, and nothing is stopped on a guess.
    if reachable and len({child.node_id for child in reachable}) == len(reachable):
        return reachable
    if issued:
        raise RecipeRetryLater("unknown JobRun exact target is not reachable")
    # A Spark that holds a fence for a missing order loses it on its next
    # heartbeat.
    retire_as_unknown(
        "recipe.artifact-job",
        artifact.id,
        BookkeepingReason.EVIDENCE_MISMATCH,
        "artifact job has no issued order on the run",
    )
    return None


def _switch_stops_run_now(operation: Job | None, run_id: str) -> bool:
    """Whether a profile run or install child is in its Stop phase for the run.

    A load that replaces a run on the same Sparks stops it inside its own
    run-switch, so that child owns the Stop while its current phase is this
    run's Stop.  Progress that cannot be read proves no ownership.
    """

    if operation is None or operation.kind != ProfileChildJobKind.RUN_SWITCH.value:
        return False
    payload = read_row_column(operation, "payload")
    result = read_row_column(operation, "result")
    if isinstance(payload, Residue) or isinstance(result, Residue):
        return False
    try:
        plan = read_stored_model(
            RunSwitchJobPayload, canonical_message(payload), strict=True, from_json=True
        ).plan
        current = read_stored_model(
            RunSwitchOperationResult,
            canonical_message(result),
            strict=True,
            from_json=True,
        )
    except TypeError, ValueError:
        return False
    phase_index, item_index = current.phase_index, current.item_index
    return (
        phase_index < len(plan.phases)
        and item_index < len(plan.stops)
        and plan.phases[phase_index].kind == ProfileChildPhase.STOP.value
        and plan.stops[item_index].run_id == run_id
    )


class ProfileJobRunStopMixin:
    def _profile_jobrun_stop_in_session(
        self,
        session: Session,
        *,
        run: RecipeRun,
        nodes: Sequence[RunNode],
        installation: RecipeInstallation,
        authority_revision: str,
        target_node_ids: Sequence[str],
        stop_plan_digest: str,
        actor: str,
        request_id: str,
        profile_application_id: str,
        workload_intent_ordinal: int,
        now: datetime,
    ) -> Job | Residue | None:
        with _stop_contention_boundary(session):
            return self._profile_jobrun_stop_in_session_body(
                session,
                run=run,
                nodes=nodes,
                installation=installation,
                authority_revision=authority_revision,
                target_node_ids=target_node_ids,
                stop_plan_digest=stop_plan_digest,
                actor=actor,
                request_id=request_id,
                profile_application_id=profile_application_id,
                workload_intent_ordinal=workload_intent_ordinal,
                now=now,
            )

    def _profile_jobrun_stop_in_session_body(
        self,
        session: Session,
        *,
        run: RecipeRun,
        nodes: Sequence[RunNode],
        installation: RecipeInstallation,
        authority_revision: str,
        target_node_ids: Sequence[str],
        stop_plan_digest: str,
        actor: str,
        request_id: str,
        profile_application_id: str,
        workload_intent_ordinal: int,
        now: datetime,
    ) -> Job | Residue | None:
        """Queue exact JobRun runtime Stops under the accepted profile Stop.

        The accepted profile Stop is the authority for the JobRun runtime Stops.
        When its progress, owner or plan cannot be read, nothing is stopped on a
        guess: the damage is retired as unknown (a :class:`Residue`) and the
        caller's retry asks again.  A JobRun whose exact identity does not match
        the run is refused as a security edge, never stopped.
        """
        service = typing_cast("RecipeOperationService", self)

        application = session.get(FleetProfileApplication, profile_application_id)
        try:
            switch_adapter = (
                _persisted_profile_progress(application).switch_adapter
                if application is not None
                else None
            )
        except ValueError as error:
            return retire_as_unknown(
                "recipe.profile-stop",
                profile_application_id,
                BookkeepingReason.PERSISTED_STATE_DAMAGED,
                f"current profile Stop progress is invalid: {error}",
            )
        matching_children = (
            [
                child
                for child in switch_adapter.pending_children
                if (
                    child.kind == ProfileChildPhase.STOP.value
                    and switch_adapter.queue[child.queue_index].id == run.id
                )
                or (
                    child.kind in {"run", "install"}
                    and _switch_stops_run_now(
                        session.get(Job, child.operation_id), run.id
                    )
                )
            ]
            if switch_adapter is not None
            else []
        )
        profile_operation = (
            session.get(Job, matching_children[0].operation_id)
            if len(matching_children) == 1
            else None
        )
        if application is None or profile_operation is None:
            return retire_as_unknown(
                "recipe.profile-stop",
                profile_application_id,
                BookkeepingReason.EVIDENCE_UNAVAILABLE,
                "current profile Stop owner is unavailable",
            )
        try:
            profile_parent = read_stored_model(
                RunSwitchJobPayload,
                canonical_message(read_row_column(profile_operation, "payload")),
                strict=True,
                from_json=True,
            )
            run_switch_plan = profile_parent.plan
            stop_impacts = [
                item for item in run_switch_plan.stops if item.run_id == run.id
            ]
            expected_targets = (
                tuple(run_switch_plan.profile_stop_scope.target_node_ids)
                if run_switch_plan.profile_stop_scope is not None
                else tuple(node.node_id for node in nodes)
            )
            if len(stop_impacts) != 1 or tuple(sorted(target_node_ids)) != tuple(
                sorted(expected_targets)
            ):
                raise InvalidValue(
                    "accepted profile has no unique Stop for this run",
                    reason=InvalidRequestReason.NOT_FOUND,
                )
        except (TypeError, ValueError) as error:
            return retire_as_unknown(
                "recipe.profile-stop",
                profile_application_id,
                BookkeepingReason.PERSISTED_STATE_DAMAGED,
                f"accepted profile Stop plan is invalid: {error}",
            )

        run_node_by_id = {node.node_id: node for node in nodes}
        reachable_node_ids = set(target_node_ids)
        target_rows: list[tuple[ArtifactJob, AgentOperation, RecipeStopPayload]] = []
        unissued_artifacts: list[ArtifactJob] = []
        adapter = ArtifactJobAdapter(session)
        for artifact in session.scalars(
            select(ArtifactJob)
            .where(ArtifactJob.run_id == run.id)
            .order_by(ArtifactJob.created_at, ArtifactJob.id)
        ):
            if artifact.operation_id is None and not _issued_orders_off_link(
                session, artifact
            ):
                if artifact_job_states.preparation_of(artifact) is None:
                    # Submitted without an order: nothing was ever issued for
                    # it, so there is no runtime to stop and it is superseded
                    # like an unissued job.
                    retire_as_unknown(
                        "recipe.artifact-job",
                        artifact.id,
                        BookkeepingReason.ROW_INCOMPLETE,
                        "submitted artifact job has no JobRun identity",
                    )
                unissued_artifacts.append(artifact)
                continue
            if not _jobrun_effect_may_remain(adapter, artifact):
                # An ended job left nothing on its Spark for this Stop to reach.
                continue
            source_operations = _exact_jobrun_sources(
                session, artifact, (), run_node_by_id
            )
            if source_operations is None:
                # None of its orders was issued: it is superseded unissued.
                unissued_artifacts.append(artifact)
                continue
            for source_operation in source_operations:
                if source_operation.node_id not in reachable_node_ids:
                    continue
                try:
                    request = read_stored_model(
                        RecipeJobRunRequest,
                        canonical_message(read_row_column(source_operation, "payload")),
                        from_json=True,
                    )
                    stop = stop_payload_from_job_run(
                        request,
                        cancel_pending_start=True,
                    )
                except (TypeError, ValueError) as error:
                    raise RecipeRequestInvalid(
                        "artifact JobRun request cannot authorize exact Stop",
                        reason=InvalidRequestReason.MALFORMED,
                    ) from error
                # Its identity (job, run, installation, generation ceiling, the
                # container named) is proven with the target below.
                target_rows.append((artifact, source_operation, stop))

        targets = [
            ProfileJobRunStopTarget(
                artifact_job_id=artifact.id,
                source_job_id=source_operation.parent_job_id,
                source_operation_id=source_operation.id,
                node_id=source_operation.node_id,
                stop_payload_sha256=hashlib.sha256(canonical_message(stop)).hexdigest(),
            )
            for artifact, source_operation, stop in target_rows
        ]
        try:
            authorization = ProfileJobRunStopAuthorization(
                schema_version=1,
                profile_application_id=application.id,
                profile_operation_id=profile_operation.id,
                profile_digest=application.profile_digest,
                profile_plan_digest=application.plan_digest,
                profile_step=application.current_step,
                run_id=run.id,
                installation_id=run.installation_id,
                recipe_revision_id=installation.recipe_revision_id,
                mapping_id=run.mapping_id,
                mapping_generation=run.mapping_generation,
                run_generation=run.run_generation,
                plan_digest=run.plan_digest,
                stop_plan_digest=stop_plan_digest,
                workload_intent_ordinal=workload_intent_ordinal,
                run_node_ids=[node.node_id for node in nodes],
                reachable_node_ids=sorted(reachable_node_ids),
                missing_node_ids=(
                    list(run_switch_plan.profile_stop_scope.missing_node_ids)
                    if run_switch_plan.profile_stop_scope is not None
                    else []
                ),
                targets=targets,
                unissued_artifact_job_ids=sorted(
                    artifact.id for artifact in unissued_artifacts
                ),
            )
            validate_profile_stop_owner(session, authorization, now=now)
            for target, row in zip(targets, target_rows, strict=True):
                validate_profile_jobrun_stop_target(
                    session, authorization, target, row[2], now=now
                )
        except ProfileStopAuthorityError as error:
            # Drift in the Controller's own records: re-planned, never refused.
            raise RecipeRequestInvalid(
                "accepted profile does not authorize this exact JobRun Stop: "
                + str(error)[:240],
                reason=error.typed_reason or InvalidRequestReason.SUPERSEDED,
            ) from error
        except UnknownOutcomeError:
            raise
        except (TypeError, ValueError) as error:
            raise RecipeRequestInvalid(
                "accepted profile JobRun Stop authority is unreadable: "
                + str(error)[:240],
                reason=InvalidRequestReason.MALFORMED,
            ) from error

        for artifact in unissued_artifacts:
            ArtifactJobAdapter(session).settle(
                artifact,
                CancelRequested(None, "superseded before JobRun issuance"),
                now,
                reason="superseded before JobRun issuance by profile intent",
            )
        if not target_rows:
            return None

        grouped: dict[str, list[tuple[RecipeStopPayload, ProfileJobRunStopTarget]]] = {}
        for (_artifact, source_operation, stop), target in zip(
            target_rows, targets, strict=True
        ):
            grouped.setdefault(source_operation.node_id, []).append((stop, target))
        for node_items in grouped.values():
            node_items.sort(
                key=lambda item: (item[1].artifact_job_id, item[1].source_operation_id)
            )
        phase_count = max(len(items) for items in grouped.values())
        phases = tuple(
            tuple(
                (node_id, grouped[node_id][index][0])
                for node_id in sorted(grouped)
                if index < len(grouped[node_id])
            )
            for index in range(phase_count)
        )
        node_payloads = tuple(
            (node_id, grouped[node_id][0][0]) for node_id in sorted(grouped)
        )
        transition_run(run, RunState.STOPPING, now=now)
        run.route_error = "profile Stop is confirming every exact JobRun runtime"
        job = service._queue_in_session(
            session,
            kind=WireAgentOperation.RECIPE_STOP.value,
            owner_kind="run",
            owner_id=run.id,
            plan_digest=stop_plan_digest,
            actor=actor,
            request_id=request_id,
            node_payloads=node_payloads,
            phases=phases,
            authority_digest=authority_revision,
            now=now,
            workload_intent_ordinal=workload_intent_ordinal,
            job_context={
                "execution_mode": "profile-jobrun-stop",
                "profile_application_id": application.id,
                "profile_operation_id": profile_operation.id,
                "profile_stop_authorization": controller_recipe_document(authorization),
            },
        )
        try:
            ProfileJobRunStopJob.model_validate_parent(
                ProfileJobRunStopJob.model_validate_json(
                    canonical_message(read_row_column(job, "payload"))
                ).model_dump(mode="json")
            )
        except (TypeError, ValueError) as error:
            raise RecipeRequestInvalid(
                "profile JobRun Stop parent contract is invalid",
                reason=InvalidRequestReason.MALFORMED,
            ) from error
        return job

    @staticmethod
    def _one_shot_stop_prerequisite(
        session: Session,
        run_id: str,
        now: datetime,
        *,
        target_node_ids: Sequence[str] | None = None,
    ) -> RecipeArtifactJobCancellationPending | None:
        with _stop_contention_boundary(session):
            return ProfileJobRunStopMixin._one_shot_stop_prerequisite_body(
                session, run_id, now, target_node_ids=target_node_ids
            )

    @staticmethod
    def _one_shot_stop_prerequisite_body(
        session: Session,
        run_id: str,
        now: datetime,
        *,
        target_node_ids: Sequence[str] | None = None,
    ) -> RecipeArtifactJobCancellationPending | None:
        target_scope = set(target_node_ids) if target_node_ids is not None else None
        # An ended job never blocks a Stop: a job whose stop could not be confirmed
        # ended ``cancelled`` with its residue recorded in its evidence, and a
        # legacy ``failed`` job that lost its lease did too (core rule 4).  Only a
        # job still being cancelled waits, and it completes by itself.
        active = tuple(
            session.scalars(
                select(ArtifactJob)
                .where(
                    ArtifactJob.run_id == run_id,
                    artifact_job_states.sql_preparing_or_live(ArtifactJob),
                )
                .order_by(ArtifactJob.created_at, ArtifactJob.id)
            )
        )
        pending: RecipeArtifactJobCancellationPending | None = None
        for artifact in active:
            # A job whose link names no issued order is read through the order
            # issued for it, as its exact Stop is.
            off_link = _issued_orders_off_link(session, artifact)
            if (
                target_scope is not None
                and not ProfileJobRunStopMixin._artifact_job_targets(
                    session, artifact, off_link, target_scope
                )
            ):
                continue
            if len(off_link) > 1:
                # No identity names which issued order is the job's: nothing is
                # settled on a guess, and the Stop is held.
                raise RecipeRetryLater("artifact job has several issued orders")
            if not off_link and artifact.operation_id is None:
                if artifact_job_states.preparation_of(artifact) is None:
                    # Submitted without an order: nothing was ever issued for it,
                    # so it is superseded like an unissued job.
                    retire_as_unknown(
                        "recipe.artifact-job",
                        artifact.id,
                        BookkeepingReason.ROW_INCOMPLETE,
                        "submitted artifact job has no operation identity",
                    )
                ArtifactJobAdapter(session).settle(
                    artifact,
                    CancelRequested(None, SupersedeCode.SUPERSEDED_BY_INTENT),
                    now,
                    reason=SupersedeCode.SUPERSEDED_BY_INTENT,
                )
                continue
            order_id = off_link[0].parent_job_id if off_link else artifact.operation_id
            parent = session.get(Job, order_id)
            children = off_link or tuple(
                session.scalars(
                    select(AgentOperation)
                    .where(AgentOperation.parent_job_id == order_id)
                    .with_for_update(of=AgentOperation)
                )
            )
            if (
                parent is None
                or parent.kind != WireAgentOperation.RECIPE_JOB_RUN.value
                or _parent_identity(parent, "owner_id") != artifact.id
                or len(children) != 1
                or children[0].node_id not in parent.targets
            ):
                # Damaged order bookkeeping: a re-plan reads the same rows, so
                # it never holds the Stop (a Spark reports its cancel only under
                # a parent that names it). Its run fences the order: the host
                # grant refuses its container once the run has ended, and the
                # job settles then.
                retire_as_unknown(
                    "recipe.artifact-job",
                    artifact.id,
                    BookkeepingReason.EVIDENCE_MISMATCH,
                    "artifact job order does not match its job",
                )
                continue
            if (
                parent.state == LifecycleState.CANCELLED.value
                and children[0].state == LifecycleState.CANCELLED.value
                and children[0].current_attempt == 0
            ):
                ArtifactJobAdapter(session).settle(
                    artifact,
                    Reported(
                        Outcome.CANCELLED,
                        effect=Effect.NONE,
                        reason=SupersedeCode.SUPERSEDED_BY_INTENT,
                    ),
                    now,
                    reason=SupersedeCode.SUPERSEDED_BY_INTENT,
                )
                continue
            source = children[0]
            if source.current_attempt > 0 and not attempt_is_live(
                source, AgentOperationAdapter.attempt_of(session, source), now
            ):
                # A lost job has no attempt left to receipt its cancellation:
                # it never holds the Stop, whose exact JobRun Stop ends it.
                continue
            deadline = superseded_cancellation_deadline(
                read_row_column(parent, "result")
            )
            if deadline is None:
                # The run Stop's cancellation
                # (``request_run_job_cancellation_in_session``) recorded none
                # on this order, and a re-plan reads the same rows. The run
                # fences it (the host grant refuses its container once the run
                # has ended), and the exact JobRun Stop ends a job whose
                # runtime may remain.
                retire_as_unknown(
                    "recipe.artifact-job",
                    artifact.id,
                    BookkeepingReason.EVIDENCE_MISMATCH,
                    "artifact job order records no cancellation",
                )
                continue
            # The order carries the run Stop's cancel: the job mirrors it
            # (``cancelling``, or ended already) and reports the wait. A job
            # whose link names another order is never projected from that one.
            if not off_link:
                ArtifactJobAdapter(session).project(
                    artifact,
                    now,
                    reason=WaitReason.JOB_STOP_UNCONFIRMED,
                )
            if pending is None:
                pending = RecipeArtifactJobCancellationPending(
                    job_id=parent.id,
                    observe_due_at=now + timedelta(seconds=5),
                    observation_deadline=deadline,
                )
        return pending

    @staticmethod
    def _artifact_job_targets(
        session: Session,
        artifact: ArtifactJob,
        off_link: Sequence[AgentOperation],
        target_node_ids: set[str],
    ) -> bool:
        """Whether the job's order was sent to a Spark in the Stop's scope.

        The order's own rows name its Spark: the issued orders of a job whose
        link names none issued, else the orders its link names.
        """

        if off_link:
            return any(order.node_id in target_node_ids for order in off_link)
        if artifact.operation_id is None:
            return False
        return any(
            node_id in target_node_ids
            for node_id in session.scalars(
                select(AgentOperation.node_id).where(
                    AgentOperation.parent_job_id == artifact.operation_id
                )
            )
        )

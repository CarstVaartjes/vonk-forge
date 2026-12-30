"""Stop dispatch for digest-bound recipe operations."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
)
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.recipe_operations import RecipeStartPayload, RecipeStopPayload
from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import (
    ConstraintReplay,
    admitting,
    is_admission_contention,
)
from vonk_control.bounded_json import require_mapping
from vonk_control.distributed_recovery.common import (
    recovery_start_plan,
    run_node_reports_absent,
    settle_absent_run_in_session,
)
from vonk_control.distributed_recovery.lifecycle import (
    DistributedLifecycleError,
    DistributedRecoveryInvalid,
)
from vonk_control.gateway.litellm import ServedModelInfo
from vonk_control.jobs.documents import (
    DistributedRecoveryMarker,
    ProfilePartialStop,
    RecipeStopParent,
    controller_recipe_document,
)
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Residue,
    retire_as_unknown,
)
from vonk_control.lifecycle.recipe_operation import RecipeOperationAdapter
from vonk_control.models.execution import RecipeRun, RunNode
from vonk_control.models.jobs import Job
from vonk_control.optimistic import bounded_lock_wait
from vonk_control.recipe_operations.contracts import RecipeOperationContext
from vonk_control.recipe_operations.errors import (
    RecipeOperationConflict,
    RecipeRequestInvalid,
    RecipeRetryLater,
    _RouteNotWithdrawn,
)
from vonk_control.recipe_operations.impact_plans import StopPlan
from vonk_control.recipe_operations.intent import (
    _enrolled_targets,
    _shared_workload_intent,
)
from vonk_control.recipe_operations.interfaces import (
    RecipeOperationView,
    new_recipe_job,
)
from vonk_control.recipe_operations.observation_helpers import _active_recipe_revision
from vonk_control.recipe_operations.progress import _role_phases, _topology_order
from vonk_control.recipe_operations.results import _validated_result
from vonk_control.recipe_operations.run_transitions import end_unfinished_run
from vonk_control.recipe_operations.stop_payloads import (
    RecipeStopAuthorityError,
    durable_run_stop_payloads,
)
from vonk_control.recipe_routes.shared import route_publication_transaction
from vonk_control.runs.admission import RunAdmissionBusy
from vonk_control.runs.states import transition_run
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import read_stored_model, serialize_json_value

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


class StopDispatchMixin:
    def _dispatch_stop_after_withdrawal(
        self,
        run_id: str,
        *,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None,
        profile_target_node_ids: Sequence[str] | None,
    ) -> RecipeOperationView:
        """Queue the Stop in one short transaction, if the route is still gone."""
        service = typing_cast("RecipeOperationService", self)

        now = service._clock()
        # Read before the transaction opens: no file is hashed under row locks.
        served = (
            service._route_publications.served_model_info()
            if service._route_publications is not None
            else ServedModelInfo()
        )
        try:
            transaction = (
                service._route_publications.publication_transaction()
                if service._route_publications is not None
                else route_publication_transaction(service._sessions)
            )
            with admitting(), transaction as session:
                existing = service._idempotent_job_in_session(
                    session,
                    request_id,
                    WireAgentOperation.RECIPE_STOP.value,
                    None,
                    owner_kind="run",
                    owner_id=run_id,
                )
                if existing is None:
                    raise RecipeRetryLater("accepted Stop disappeared")
                # The pending-Stop reconciler ends an accepted Stop holding only
                # its Job lock, so lock the Job (before the run, as the claim
                # and defer paths do) and re-read it: a Stop ended meanwhile is
                # replayed, never given children or a different outcome.
                existing = session.get(Job, existing.id, populate_existing=True)
                if existing is None:
                    raise RecipeRetryLater("accepted Stop disappeared")
                document = service._service_stop_document(existing)
                review = document.service_stop_review
                if (
                    review is None
                    or review.stage == "dispatched"
                    or existing.state != LifecycleState.RUNNING.value
                ):
                    return service._view(existing, session=session)
                existing.version += 1
                with bounded_lock_wait(session):
                    session.flush()
                document, admitted = service._check_service_stop(session, existing)
                if service._route_publications is not None and (
                    not service._route_publications.withdrawal_complete_in_session(
                        session, frozenset({run_id}), served
                    )
                ):
                    # A competing publication listed the run again, or the
                    # withdrawal was superseded before it completed.
                    raise _RouteNotWithdrawn(run_id)
                run = session.get(RecipeRun, run_id)
                assert run is not None
                job = service._complete_absent_stop_in_session(
                    session,
                    run=run,
                    admitted=admitted,
                    actor=actor,
                    request_id=request_id,
                    workload_intent_ordinal=workload_intent_ordinal,
                    now=now,
                    accepted_parent=existing,
                )
                if job is not None:
                    return service._view(job, session=session)
                job = service._queue_stop_in_session(
                    session,
                    run=run,
                    admitted=admitted,
                    actor=actor,
                    request_id=request_id,
                    workload_intent_ordinal=workload_intent_ordinal,
                    now=now,
                    profile_target_node_ids=profile_target_node_ids,
                    accepted_parent=existing,
                )
                run.route_error = None
        except ConstraintReplay as duplicate:
            return duplicate.replay(
                lambda: service._idempotent(
                    request_id,
                    WireAgentOperation.RECIPE_STOP.value,
                    None,
                    owner_kind="run",
                    owner_id=run_id,
                )
            )
        except StaleDataError as error:
            raise RunAdmissionBusy("stop admission is busy") from error
        except OperationalError as error:
            if not is_admission_contention(error):
                raise
            raise RunAdmissionBusy("stop admission is busy") from error
        return service.get(job.id)

    @staticmethod
    def _absent_stop_nodes(
        session: Session,
        run: RecipeRun,
        admitted: StopPlan,
        now: datetime,
        *,
        lock: bool,
    ) -> tuple[RunNode, ...] | None:
        """The run's ranks when every one is already reported not running."""

        if admitted.missing_node_ids:
            return None
        statement = (
            select(RunNode)
            .where(RunNode.run_id == run.id)
            .order_by(RunNode.rank, RunNode.node_id)
        )
        if lock:
            statement = statement.with_for_update(of=RunNode)
        nodes = tuple(session.scalars(statement))
        if not nodes or not all(
            run_node_reports_absent(run, node, now) for node in nodes
        ):
            return None
        return nodes

    def _complete_absent_stop_in_session(
        self,
        session: Session,
        *,
        run: RecipeRun,
        admitted: StopPlan,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None,
        now: datetime,
        accepted_parent: Job | None = None,
    ) -> Job | None:
        """Finish a Stop whose ranks every Spark already reports as not running.

        There is nothing left to stop: the Sparks' own current report is the
        proof, so the run is recorded stopped, its ports and memory are released
        and the Stop succeeds without an agent round trip.
        """
        service = typing_cast("RecipeOperationService", self)

        nodes = service._absent_stop_nodes(session, run, admitted, now, lock=True)
        if nodes is None:
            return None
        ordinal = service._admit_workload_intent(
            session,
            kind=WireAgentOperation.RECIPE_STOP.value,
            targets=sorted(node.node_id for node in nodes),
            workload_intent_ordinal=workload_intent_ordinal,
            now=now,
            accepted=accepted_parent is not None,
        )
        settle_absent_run_in_session(session, run, nodes, now)
        retained_review = None
        if accepted_parent is not None:
            retained_review = service._service_stop_document(
                accepted_parent
            ).service_stop_review
            assert retained_review is not None
            retained_review = retained_review.model_copy(update={"stage": "dispatched"})
        payload = RecipeStopParent(
            schema_version=1,
            owner_kind="run",
            owner_id=run.id,
            plan_digest=admitted.plan_digest,
            service_stop_review=retained_review,
            workload_intent_ordinal=ordinal,
        )
        job = new_recipe_job(
            id=accepted_parent.id if accepted_parent is not None else str(uuid.uuid4()),
            request_id=request_id,
            kind=WireAgentOperation.RECIPE_STOP.value,
            state=LifecycleState.SUCCEEDED.value,
            actor=actor,
            authority_revision=admitted.authority_digest.removeprefix("sha256:"),
            targets=sorted(node.node_id for node in nodes),
            payload_digest=hashlib.sha256(canonical_message(payload)).hexdigest(),
            payload=controller_recipe_document(payload),
            result=serialize_json_value(
                _validated_result(
                    WireAgentOperation.RECIPE_STOP.value, {RunState.STOPPED.value: True}
                )
            ),
            created_at=now,
            updated_at=now,
        )
        if accepted_parent is not None:
            RecipeOperationAdapter().finish(accepted_parent, now, failed=False)
            accepted_parent.result = serialize_json_value(
                _validated_result(job.kind, read_row_column(job, "result"))
            )
            accepted_parent.payload = dict(
                require_mapping(
                    controller_recipe_document(service._service_stop_document(job)),
                    "recipe Stop parent",
                )
            )
            accepted_parent.payload_digest = job.payload_digest
            accepted_parent.updated_at = now
            job = accepted_parent
        else:
            session.add(job)
        session.flush()
        return job

    def queue_recovery_stop_in_session(
        self,
        session: Session,
        run_id: str,
        *,
        recovery_context: DistributedRecoveryMarker,
        workload_intent_ordinal: int,
        now: datetime,
    ) -> Job | Residue:
        """Queue an accepted-run recovery through the canonical Stop owner.

        The caller already owns the route-publication transaction and has
        withdrawn this run's route.  Keeping the Stop admission and queue write
        in that transaction makes duplicate recovery ticks and newer workload
        intent serialize against the same run and node facts.

        A recovery whose scope is no longer current, or whose stored continuation
        or start authority is damaged, queues nothing: the damage is retired as
        unknown (a :class:`Residue`).  A scope that is only not current yet
        (``EVIDENCE_UNAVAILABLE``) is retried on the next pass; damaged
        authority is settled by the recovery owner as unrecoverable.  Either way
        the owner goes on to the next run.
        """
        service = typing_cast("RecipeOperationService", self)

        run = session.get(RecipeRun, run_id)

        if run is not None:
            run.version += 1
        if (
            run is None
            or run.state != RunState.RUNNING
            or run.route_state != RouteState.WITHDRAWN
        ):
            return retire_as_unknown(
                "recipe.recovery",
                run_id,
                BookkeepingReason.EVIDENCE_UNAVAILABLE,
                "recovery Stop scope is no longer current",
            )
        if type(workload_intent_ordinal) is not int or workload_intent_ordinal < 1:
            return retire_as_unknown(
                "recipe.recovery",
                run_id,
                BookkeepingReason.PERSISTED_STATE_DAMAGED,
                "recovery workload intent is invalid",
            )
        try:
            decoded = recovery_start_plan(
                recovery_context,
                now=now,
                require_unexpired=False,
            )
        except DistributedLifecycleError as error:
            return retire_as_unknown(
                "recipe.recovery",
                run_id,
                BookkeepingReason.PERSISTED_STATE_DAMAGED,
                f"recovery continuation is invalid: {error}",
            )
        if decoded is None:
            return retire_as_unknown(
                "recipe.recovery",
                run_id,
                BookkeepingReason.ROW_INCOMPLETE,
                "recovery continuation is missing",
            )
        start_phases, marker = decoded
        nodes = tuple(
            session.scalars(
                select(RunNode)
                .where(RunNode.run_id == run.id)
                .order_by(RunNode.rank, RunNode.node_id)
            )
        )
        if (
            len(nodes) != 1
            or len(start_phases) != 1
            or len(start_phases[0]) != 1
            or start_phases[0][0][0] != nodes[0].node_id
        ):
            return retire_as_unknown(
                "recipe.recovery",
                run_id,
                BookkeepingReason.EVIDENCE_MISMATCH,
                "recovery Start rank set is invalid",
            )
        start_payload = start_phases[0][0][1]
        try:
            accepted_start = read_stored_model(
                RecipeStartPayload, canonical_message(start_payload), from_json=True
            )
        except (TypeError, ValueError) as error:
            return retire_as_unknown(
                "recipe.recovery",
                run_id,
                BookkeepingReason.PERSISTED_STATE_DAMAGED,
                f"recovery Start payload is invalid: {error}",
            )
        if (
            str(accepted_start.run_id) != run.id
            or accepted_start.plan_digest != run.plan_digest
            or accepted_start.run_generation != run.run_generation
            or accepted_start.run_generation <= 1
            or accepted_start.compiled_execution_plan.runtime.placement.rank != 0
            or accepted_start.compiled_execution_plan.runtime.placement.role
            != "entrypoint"
        ):
            return retire_as_unknown(
                "recipe.recovery",
                run_id,
                BookkeepingReason.EVIDENCE_MISMATCH,
                "recovery Start differs from accepted run",
            )
        request_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                "vonk:singleton-recovery-stop:"
                f"{run.id}:{accepted_start.run_generation}:{marker.deadline}",
            )
        )
        existing = service._idempotent_job_in_session(
            session,
            request_id,
            WireAgentOperation.RECIPE_STOP.value,
            None,
            owner_kind="run",
            owner_id=run.id,
        )
        if existing is not None:
            return existing
        admitted = service._stop_plan_in_session(session, run.id, lock=True)
        if (
            not admitted.allowed
            or admitted.authority_digest != run.plan_digest
            or {item.node_id for item in admitted.nodes} != {nodes[0].node_id}
        ):
            return retire_as_unknown(
                "recipe.recovery",
                run_id,
                BookkeepingReason.EVIDENCE_UNAVAILABLE,
                "recovery Stop admission is blocked",
            )
        try:
            return service._queue_stop_in_session(
                session,
                run=run,
                admitted=admitted,
                actor="system:singleton-recovery",
                request_id=request_id,
                workload_intent_ordinal=workload_intent_ordinal,
                now=now,
                job_context={"recovery": controller_recipe_document(recovery_context)},
                stop_run_generation=accepted_start.run_generation - 1,
            )
        except RecipeOperationConflict as error:
            if (
                isinstance(error, RecipeRequestInvalid)
                and error.typed_reason is InvalidRequestReason.SUPERSEDED
            ):
                raise DistributedRecoveryInvalid(
                    "singleton recovery was superseded by a newer workload intent",
                    reason=InvalidRequestReason.SUPERSEDED,
                ) from error
            raise

    def end_unfinished_run_in_session(
        self,
        session: Session,
        run: RecipeRun,
        now: datetime,
        *,
        version_before: int,
        note: str,
    ) -> RunState:
        """End a run no live work owns: its exact Stop, else lost.

        The Stop is admitted under the intent its enrolled Sparks share now (it takes no
        new intent, so it never cancels newer work); with no shared intent the
        run is ``lost`` and its Sparks' owner finds it. The request key names
        the run's generation and version, so ending it again after an
        unobserved Stop is a new request, never a replay.
        """

        service = typing_cast("RecipeOperationService", self)
        node_ids = tuple(
            session.scalars(select(RunNode.node_id).where(RunNode.run_id == run.id))
        )
        ordinal = _shared_workload_intent(session, _enrolled_targets(session, node_ids))
        end_unfinished_run(
            service,
            session,
            run,
            now,
            actor="system:run-reaper",
            request_id=str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"vonk:recipe-run-reaper:{run.id}:{run.run_generation}"
                    f":{version_before}",
                )
            ),
            ordinal=ordinal,
            note=note,
        )
        return RunState(run.state)

    def _exact_stop_authority(
        self,
        session: Session,
        run: RecipeRun,
        admitted: StopPlan,
        *,
        stop_run_generation: int | None = None,
    ) -> tuple[tuple[str, ...] | None, Mapping[str, RecipeStopPayload], set[str]]:
        """Bind exact run identity before route withdrawal or destructive work.

        Current consent and durable run/rank ownership authorize Stop. Historical
        Start evidence is disposable. Unreadable topology stops exact targets
        together; mismatched target ownership remains a security refusal.
        """

        revision = _active_recipe_revision(session, admitted.recipe_revision_id)
        stop_order = (
            _topology_order(read_row_column(revision, "document"), "stop_order")
            if revision is not None
            else None
        )
        if stop_order is None:
            retire_as_unknown(
                "recipe.stop-order",
                run.id,
                BookkeepingReason.EVIDENCE_UNAVAILABLE,
                "recipe topology is unreadable; the targets are stopped together",
            )
        generation = (
            run.run_generation if stop_run_generation is None else stop_run_generation
        )
        try:
            exact_stop_payloads = durable_run_stop_payloads(
                session,
                run,
                admitted.nodes,
                run_generation=generation,
                cancel_pending_start=True,
            )
        except RecipeStopAuthorityError as error:
            # The run's stored ownership moved on or cannot be read: the Stop
            # is not issued, and its owner observes or re-plans it.
            if isinstance(error, UnknownOutcomeError):
                raise RecipeRetryLater(
                    "recipe Stop exact target ownership is unavailable"
                ) from error
            raise RecipeRequestInvalid(
                "recipe Stop exact target ownership differs",
                reason=InvalidRequestReason.SUPERSEDED,
            ) from error
        target_ids = set(admitted.target_node_ids)
        if not target_ids or not target_ids <= set(exact_stop_payloads):
            raise RecipeRetryLater(
                "recipe Stop target lacks its exact durable Start authority"
            )
        return stop_order, exact_stop_payloads, target_ids

    def _queue_stop_in_session(
        self,
        session: Session,
        *,
        run: RecipeRun,
        admitted: StopPlan,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None,
        now: datetime,
        job_context: object | None = None,
        stop_run_generation: int | None = None,
        profile_target_node_ids: Sequence[str] | None = None,
        accepted_parent: Job | None = None,
    ) -> Job:
        service = typing_cast("RecipeOperationService", self)
        stop_order, exact_stop_payloads, target_ids = service._exact_stop_authority(
            session, run, admitted, stop_run_generation=stop_run_generation
        )
        context = (
            RecipeOperationContext.model_validate_json(canonical_message(job_context))
            if job_context is not None
            else RecipeOperationContext()
        )
        plan_digest = admitted.plan_digest
        if accepted_parent is not None:
            # An accepted Stop stops its run as it is now (the payloads just
            # derived, at its current generation), in the role order accepted
            # with it.
            parent_document = service._service_stop_document(accepted_parent)
            plan_digest = parent_document.plan_digest
            review = parent_document.service_stop_review
            assert review is not None
            if review.stop_order is not None:
                stop_order = tuple(review.stop_order)
            context.service_stop_review = review.model_copy(
                update={"stage": "dispatched"}
            )

        if stop_order is not None and profile_target_node_ids is not None:
            reachable_roles = {
                node.role for node in admitted.nodes if node.node_id in target_ids
            }
            stop_order = tuple(role for role in stop_order if role in reachable_roles)

        if admitted.missing_node_ids:
            context.profile_partial_stop = ProfilePartialStop(
                target_node_ids=list(admitted.target_node_ids),
                missing_node_ids=list(admitted.missing_node_ids),
            )
        stop_payloads = tuple(
            (
                node.node_id,
                json.loads(canonical_message(exact_stop_payloads[node.node_id])),
            )
            for node in admitted.nodes
            if node.node_id in target_ids
        )
        stop_phases = (
            _role_phases(stop_order, stop_payloads)
            if stop_order is not None
            else (stop_payloads,)
        )
        if stop_phases is None:
            stop_phases = (stop_payloads,)
        transition_run(run, RunState.STOPPING, now=now)
        job = service._queue_in_session(
            session,
            kind=WireAgentOperation.RECIPE_STOP.value,
            owner_kind="run",
            owner_id=run.id,
            plan_digest=plan_digest,
            actor=actor,
            request_id=request_id,
            node_payloads=stop_payloads,
            phases=stop_phases,
            authority_digest=admitted.authority_digest,
            now=now,
            workload_intent_ordinal=workload_intent_ordinal,
            job_context=context,
            adopt_stop_parent=accepted_parent,
        )
        session.flush()
        return job

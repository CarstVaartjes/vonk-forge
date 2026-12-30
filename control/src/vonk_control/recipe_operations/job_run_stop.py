"""Job run stop for digest-bound recipe operations."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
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
    WaitReason,
)
from vonk_agent_protocol.recipe_jobs import RecipeJobRunRequest
from vonk_agent_protocol.recipe_operations import RecipeStopPayload
from vonk_agent_protocol.state_machines import RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import is_admission_contention
from vonk_control.agent_jobs.service import AgentJobService
from vonk_control.fleet_profiles.stop_authority import (
    validate_jobrun_stop_source,
    validate_profile_jobrun_stop_target,
    validate_profile_stop_owner,
)
from vonk_control.fleet_profiles.stop_contract import (
    JobRunStopScope,
    ProfileJobRunStopJob,
    ProfileJobRunStopTarget,
    ProfileStopAuthorityError,
    jobrun_stop_key,
)
from vonk_control.jobs.documents import RecipeStopParent, controller_recipe_document
from vonk_control.lifecycle.artifact_job import ArtifactJobAdapter
from vonk_control.lifecycle.evidence import Residue
from vonk_control.lifecycle.recipe_operation import RecipeOperationAdapter
from vonk_control.models.execution import (
    ArtifactJob,
    RecipeInstallation,
    RecipeRun,
    RunNode,
)
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.optimistic import bounded_lock_wait, optimistic_lock_timeout
from vonk_control.recipe_operations.errors import (
    RecipeArtifactJobCancellationPending,
    RecipeRequestInvalid,
    RecipeRetryLater,
)
from vonk_control.recipe_operations.intent import _bound_workload_intent
from vonk_control.recipe_operations.interfaces import (
    RecipeOperationView,
    new_recipe_job,
)
from vonk_control.recipe_operations.observation_helpers import (
    _active_recipe_revision,
    _run_is_one_shot,
)
from vonk_control.recipe_operations.profile_job_run_stop import (
    _exact_jobrun_sources,
    _jobrun_effect_may_remain,
)
from vonk_control.recipe_operations.progress import (
    _parent_execution_mode,
    _parent_identity,
)
from vonk_control.recipe_operations.rank_authority import _profile_jobrun_parent
from vonk_control.recipe_operations.results import _validated_result
from vonk_control.recipe_operations.stop_payloads import stop_payload_from_job_run
from vonk_control.runs.admission import RunAdmissionBusy
from vonk_control.runs.states import transition_rank, transition_run
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import read_stored_model, serialize_json_value
from vonk_control.workload_intent import allocate_workload_intent

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


class JobRunStopMixin:
    def _stop_logical_job_run(
        self,
        run_id: str,
        *,
        plan_digest: str,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None,
        profile_target_node_ids: Sequence[str] | None = None,
        profile_application_id: str | None = None,
    ) -> RecipeOperationView | RecipeArtifactJobCancellationPending | None:
        service = typing_cast("RecipeOperationService", self)
        now = service._clock()
        with service._sessions() as session:
            existing_run = session.get(RecipeRun, run_id)
            if existing_run is None or not _run_is_one_shot(session, existing_run):
                return None
            if profile_target_node_ids is not None and profile_application_id is None:
                raise RecipeRequestInvalid(
                    "partial one-shot Stop requires current profile ownership"
                )
        try:
            with service._sessions.begin() as session:
                optimistic_lock_timeout(session)
                # The locked plan read takes the run fence every Stop continuation
                # commits under, so the lookup behind it sees this key's Stop.
                admitted = service._stop_plan_in_session(
                    session,
                    run_id,
                    lock=True,
                    profile_target_node_ids=profile_target_node_ids,
                )
                pending_job = session.scalar(
                    select(Job).where(Job.request_id == request_id)
                )
                if pending_job is not None:
                    if _parent_execution_mode(pending_job) == "profile-jobrun-stop":
                        if profile_application_id is None:
                            raise RecipeRequestInvalid(
                                "profile JobRun Stop request identity changed"
                            )
                        typed_parent = _profile_jobrun_parent(pending_job)
                        if isinstance(typed_parent, Residue):
                            # The Stop this request key already queued is in flight
                            # under its own orders; its damaged parent cannot be
                            # re-checked here, so the request adopts it (its result
                            # projection settles it).
                            return service._view(pending_job, session=session)
                        authorization = typed_parent.profile_stop_authorization
                        if (
                            typed_parent.profile_application_id
                            != profile_application_id
                            or typed_parent.owner_id != run_id
                            or typed_parent.workload_intent_ordinal
                            != workload_intent_ordinal
                        ):
                            raise RecipeRequestInvalid(
                                "profile JobRun Stop request changed its owner",
                                reason=InvalidRequestReason.CONFLICT,
                            )
                        if pending_job.state != LifecycleState.RUNNING.value:
                            # The caller's pending probe was read before this lock;
                            # the Stop has ended since. A duplicate replays it.
                            return service._view(pending_job, session=session)
                        try:
                            validate_profile_stop_owner(session, authorization, now=now)
                            for item in typed_parent.flattened_phase_items:
                                target = next(
                                    target
                                    for target in authorization.targets
                                    if target.key
                                    == jobrun_stop_key(item.node_id, item.payload)
                                )
                                validate_profile_jobrun_stop_target(
                                    session,
                                    authorization,
                                    target,
                                    item.payload,
                                    stop_parent=pending_job,
                                    now=now,
                                )
                        except (ProfileStopAuthorityError, StopIteration) as error:
                            raise RecipeRequestInvalid(
                                "profile JobRun Stop authority is stale",
                                reason=InvalidRequestReason.SUPERSEDED,
                            ) from error
                        return service._view(pending_job, session=session)
                    if (
                        pending_job.kind != WireAgentOperation.RECIPE_STOP.value
                        or _parent_identity(pending_job, "owner_id") != run_id
                        or _parent_execution_mode(pending_job) != "one-shot-jobs"
                    ):
                        raise RecipeRequestInvalid(
                            "request key was already used differently",
                            reason=InvalidRequestReason.CONFLICT,
                        )
                    bound = _bound_workload_intent(pending_job)
                    if (
                        workload_intent_ordinal is not None
                        and workload_intent_ordinal != bound
                    ):
                        # One load sends one intent under its key: another intent
                        # under the same key is key reuse, not a newer intent.
                        raise RecipeRequestInvalid(
                            "request key was already used for another workload intent",
                            reason=InvalidRequestReason.CONFLICT,
                        )
                    if not _one_shot_stop_awaits_continuation(pending_job):
                        # A completed or dispatched Stop is an immediate replay.
                        return service._view(pending_job, session=session)
                    workload_intent_ordinal = bound
                run = session.get(RecipeRun, run_id)
                # The run passed this check before the lock: the reviewed Stop names
                # a run whose records moved on, which the owner re-plans.
                if run is None or not _run_is_one_shot(session, run):
                    raise RecipeRequestInvalid(
                        "logical recipe run changed while stopping",
                        reason=InvalidRequestReason.SUPERSEDED,
                    )
                # Stop is declarative: it stops the run as it is now, so a plan
                # that moved on since the caller's preview is re-planned, never
                # refused; only a run that cannot be stopped is.
                if not admitted.allowed:
                    raise RecipeRequestInvalid(
                        "stop plan is blocked",
                        reason=InvalidRequestReason.SUPERSEDED,
                    )
                plan_digest = admitted.plan_digest
                installation = session.get(RecipeInstallation, run.installation_id)
                if installation is None:
                    raise RecipeRequestInvalid("recipe installation does not exist")
                revision = _active_recipe_revision(
                    session, installation.recipe_revision_id
                )
                # The accepted Stop plan carries the run's own authority; the recipe
                # revision's digest is used when it is readable, never required.
                authority_revision = (
                    revision.content_digest
                    if revision is not None and revision.content_digest
                    else admitted.authority_digest.removeprefix("sha256:")
                )
                nodes = tuple(
                    session.scalars(
                        select(RunNode)
                        .where(RunNode.run_id == run_id)
                        .order_by(RunNode.rank)
                    )
                )
                targets = admitted.target_node_ids
                target_nodes = tuple(
                    session.scalars(
                        select(AgentNode)
                        .where(AgentNode.node_id.in_(targets))
                        .order_by(AgentNode.node_id)
                    )
                )
                if tuple(node.node_id for node in target_nodes) != targets:
                    raise RecipeRequestInvalid("artifact workload target disappeared")
                if workload_intent_ordinal is None:
                    workload_intent_ordinal = allocate_workload_intent(session, targets)
                    AgentJobService.request_superseded_workload_cancellation_in_session(
                        session, targets, workload_intent_ordinal, now
                    )
                elif (
                    type(workload_intent_ordinal) is not int
                    or workload_intent_ordinal < 1
                    or any(
                        node.workload_intent_ordinal != workload_intent_ordinal
                        for node in target_nodes
                    )
                ):
                    raise RecipeRequestInvalid(
                        "workload intent was superseded",
                        reason=InvalidRequestReason.SUPERSEDED,
                    )
                # The one path that cancels the run's jobs: its own Stop, on
                # every continuation. No other request on these Sparks does.
                AgentJobService.request_run_job_cancellation_in_session(
                    session, run_id, targets, workload_intent_ordinal, now
                )
                if profile_application_id is not None:
                    profile_job = service._profile_jobrun_stop_in_session(
                        session,
                        run=run,
                        nodes=nodes,
                        installation=installation,
                        authority_revision=authority_revision,
                        target_node_ids=targets,
                        stop_plan_digest=admitted.plan_digest,
                        actor=actor,
                        request_id=request_id,
                        profile_application_id=profile_application_id,
                        workload_intent_ordinal=workload_intent_ordinal,
                        now=now,
                    )
                    if isinstance(profile_job, Residue):
                        # The accepted profile Stop cannot be read yet: nothing is
                        # stopped on a guess, and the profile's retry asks again.
                        raise RecipeRetryLater(
                            "the accepted profile Stop is not readable yet; it is "
                            "recorded and the stop is retried"
                        )
                    if profile_job is not None:
                        return service._view(profile_job, session=session)
                else:
                    exact_job = service._run_jobrun_stop_in_session(
                        session,
                        run=run,
                        nodes=nodes,
                        target_node_ids=targets,
                        stop_plan_digest=plan_digest,
                        actor=actor,
                        request_id=request_id,
                        workload_intent_ordinal=workload_intent_ordinal,
                        now=now,
                        pending_job=pending_job,
                    )
                    if isinstance(exact_job, RecipeArtifactJobCancellationPending):
                        return exact_job
                    if exact_job is not None:
                        return service._view(exact_job, session=session)
                payload = {
                    "schema_version": 1,
                    "owner_kind": "run",
                    "owner_id": run_id,
                    "plan_digest": plan_digest,
                    "execution_mode": "one-shot-jobs",
                    "workload_intent_ordinal": workload_intent_ordinal,
                }
                pending = service._one_shot_stop_prerequisite(
                    session,
                    run_id,
                    now,
                    target_node_ids=targets if admitted.missing_node_ids else None,
                )
                if pending is not None:
                    if pending_job is None:
                        service._insert_job(
                            session,
                            new_recipe_job(
                                id=str(uuid.uuid4()),
                                request_id=request_id,
                                kind=WireAgentOperation.RECIPE_STOP.value,
                                state=LifecycleState.RUNNING.value,
                                actor=actor,
                                authority_revision=authority_revision,
                                targets=list(targets),
                                payload_digest=hashlib.sha256(
                                    canonical_message(payload)
                                ).hexdigest(),
                                payload=controller_recipe_document(
                                    RecipeStopParent.model_validate_json(
                                        canonical_message(payload)
                                    )
                                ),
                                result=None,
                                created_at=now,
                                updated_at=now,
                            ),
                        )
                        session.flush()
                    return pending
                for node in nodes:
                    if node.node_id in targets:
                        transition_rank(node, RunState.STOPPED, now=now)
                transition_run(
                    run,
                    RunState.LOST if admitted.missing_node_ids else RunState.STOPPED,
                    now=now,
                )
                if admitted.missing_node_ids:
                    run.route_error = (
                        "incomplete multi-Spark model; missing ranks were not stopped"
                    )
                if admitted.missing_node_ids:
                    service._release_node_reservations(session, run_id, targets, now)
                else:
                    service._release(session, "run", run_id, now)
                job = pending_job or new_recipe_job(
                    id=str(uuid.uuid4()),
                    request_id=request_id,
                    kind=WireAgentOperation.RECIPE_STOP.value,
                    state=LifecycleState.SUCCEEDED.value,
                    actor=actor,
                    authority_revision=authority_revision,
                    targets=list(targets),
                    payload_digest=hashlib.sha256(
                        canonical_message(payload)
                    ).hexdigest(),
                    payload=controller_recipe_document(
                        RecipeStopParent.model_validate_json(canonical_message(payload))
                    ),
                    result=serialize_json_value(
                        _validated_result(
                            WireAgentOperation.RECIPE_STOP.value,
                            {RunState.STOPPED.value: True},
                        )
                    ),
                    created_at=now,
                    updated_at=now,
                )
                if pending_job is not None:
                    RecipeOperationAdapter().finish(pending_job, now, failed=False)
                    pending_job.result = serialize_json_value(
                        _validated_result(
                            WireAgentOperation.RECIPE_STOP.value,
                            {RunState.STOPPED.value: True},
                        )
                    )
                    pending_job.updated_at = now
                else:
                    job = service._insert_job(session, job)
                with bounded_lock_wait(session):
                    session.flush()
                return service._view(job)
        except StaleDataError as error:
            raise RecipeRetryLater(
                "artifact job changed while stopping; retry later",
                reason=WaitReason.SCOPE_CHANGED,
            ) from error
        except OperationalError as error:
            if not is_admission_contention(error):
                raise
            raise RunAdmissionBusy("stop admission is busy") from error

    def _one_shot_stop_is_pending(self, request_id: str) -> bool:
        service = typing_cast("RecipeOperationService", self)
        with service._sessions() as session:
            job = session.scalar(select(Job).where(Job.request_id == request_id))
            return job is not None and _one_shot_stop_awaits_continuation(job)

    def _run_jobrun_stop_in_session(
        self,
        session: Session,
        *,
        run: RecipeRun,
        nodes: Sequence[RunNode],
        target_node_ids: Sequence[str],
        stop_plan_digest: str,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int,
        now: datetime,
        pending_job: Job | None,
    ) -> Job | RecipeArtifactJobCancellationPending | None:
        """Freeze exact issued targets before admitting ordinary run cleanup."""
        service = typing_cast("RecipeOperationService", self)
        rows: list[tuple[ProfileJobRunStopTarget, RecipeStopPayload]] = []
        adapter = ArtifactJobAdapter(session)
        frozen: JobRunStopScope | None = None
        if pending_job is not None:
            frozen = RecipeStopParent.model_validate_json(
                canonical_message(read_row_column(pending_job, "payload")), strict=True
            ).job_run_stop_authorization
        frozen_targets: dict[str, list[ProfileJobRunStopTarget]] = {}
        for frozen_target in frozen.targets if frozen is not None else ():
            frozen_targets.setdefault(frozen_target.artifact_job_id, []).append(
                frozen_target
            )
        retired: set[str] = set()
        needs_stop = False
        for artifact in session.scalars(
            select(ArtifactJob)
            .where(ArtifactJob.run_id == run.id)
            .order_by(ArtifactJob.created_at, ArtifactJob.id)
        ):
            may_remain = _jobrun_effect_may_remain(adapter, artifact)
            frozen_for_job = frozen_targets.get(artifact.id, [])
            if not frozen_for_job and not may_remain:
                continue
            sources = _exact_jobrun_sources(
                session, artifact, frozen_for_job, target_node_ids
            )
            if sources is None:
                retired.add(artifact.id)
                continue
            if frozen is not None and not frozen_for_job:
                raise RecipeRequestInvalid(
                    "new JobRun effect escaped the accepted Stop scope",
                    reason=InvalidRequestReason.SUPERSEDED,
                )
            needs_stop |= may_remain
            for source in sources:
                request = read_stored_model(
                    RecipeJobRunRequest,
                    canonical_message(read_row_column(source, "payload")),
                    from_json=True,
                )
                payload = stop_payload_from_job_run(request, cancel_pending_start=True)
                target = ProfileJobRunStopTarget(
                    artifact_job_id=artifact.id,
                    source_job_id=source.parent_job_id,
                    source_operation_id=source.id,
                    node_id=source.node_id,
                    stop_payload_sha256=hashlib.sha256(
                        canonical_message(payload)
                    ).hexdigest(),
                )
                try:
                    validate_jobrun_stop_source(session, target, payload, run)
                except ProfileStopAuthorityError as error:
                    # Drift in the Controller's own records since the Stop was
                    # reviewed: re-planned, as the profile Stop's refusal is.
                    raise RecipeRequestInvalid(
                        "run Stop does not authorize this exact JobRun Stop: "
                        + str(error)[:240],
                        reason=error.typed_reason or InvalidRequestReason.SUPERSEDED,
                    ) from error
                rows.append((target, payload))
        # A frozen job retired since holds nothing of its own on a Spark.
        if frozen is not None and set(frozen_targets) - retired != {
            target.artifact_job_id for target, _payload in rows
        }:
            raise RecipeRetryLater("accepted JobRun Stop source disappeared")
        if not rows:
            return None
        installation = session.get(RecipeInstallation, run.installation_id)
        if installation is None:
            raise RecipeRetryLater("exact JobRun installation authority is unavailable")
        scope = JobRunStopScope(
            schema_version=1,
            run_id=run.id,
            installation_id=run.installation_id,
            recipe_revision_id=installation.recipe_revision_id,
            mapping_id=run.mapping_id,
            mapping_generation=run.mapping_generation,
            run_generation=run.run_generation,
            plan_digest=run.plan_digest,
            workload_intent_ordinal=workload_intent_ordinal,
            run_node_ids=[node.node_id for node in nodes],
            reachable_node_ids=sorted(target_node_ids),
            missing_node_ids=sorted(
                node.node_id for node in nodes if node.node_id not in target_node_ids
            ),
            targets=[target for target, _payload in rows],
            stop_plan_digest=stop_plan_digest,
        )
        if not needs_stop:
            # Each original source has now positively reported a stopped/ended
            # effect. The frozen scope remains exact; no unseen target is added.
            return None
        pending = service._one_shot_stop_prerequisite(
            session, run.id, now, target_node_ids=target_node_ids
        )
        if pending is not None:
            if pending_job is None:
                payload = {
                    "schema_version": 1,
                    "owner_kind": "run",
                    "owner_id": run.id,
                    "plan_digest": stop_plan_digest,
                    "execution_mode": "one-shot-jobs",
                    "workload_intent_ordinal": workload_intent_ordinal,
                    "job_run_stop_authorization": controller_recipe_document(scope),
                }
                session.add(
                    new_recipe_job(
                        id=str(uuid.uuid4()),
                        request_id=request_id,
                        kind=WireAgentOperation.RECIPE_STOP.value,
                        state=LifecycleState.RUNNING.value,
                        actor=actor,
                        authority_revision=rows[0][1].recipe_content_sha256,
                        targets=sorted(target_node_ids),
                        payload_digest=hashlib.sha256(
                            canonical_message(payload)
                        ).hexdigest(),
                        payload=controller_recipe_document(
                            RecipeStopParent.model_validate_json(
                                canonical_message(payload)
                            )
                        ),
                        created_at=now,
                        updated_at=now,
                    )
                )
                session.flush()
            return pending
        # A job has one target per rank (one Spark each). Sequential phases bind
        # each target without creating concurrent cleanup claims on a node.
        phases = tuple(
            ((target.node_id, json.loads(canonical_message(payload))),)
            for target, payload in rows
        )
        transition_run(run, RunState.STOPPING, now=now)
        return service._queue_in_session(
            session,
            kind=WireAgentOperation.RECIPE_STOP.value,
            owner_kind="run",
            owner_id=run.id,
            plan_digest=stop_plan_digest,
            actor=actor,
            request_id=request_id,
            node_payloads=tuple(
                {node: payload for phase in phases for node, payload in phase}.items()
            ),
            phases=phases,
            authority_digest=rows[0][1].recipe_content_sha256,
            now=now,
            workload_intent_ordinal=workload_intent_ordinal,
            job_context={
                "execution_mode": "one-shot-jobs",
                "job_run_stop_authorization": controller_recipe_document(scope),
            },
            adopt_stop_parent=pending_job,
        )

    def _profile_jobrun_stop_is_pending(self, request_id: str) -> bool:
        service = typing_cast("RecipeOperationService", self)
        with service._sessions() as session:
            job = session.scalar(select(Job).where(Job.request_id == request_id))
            if (
                job is None
                or job.kind != WireAgentOperation.RECIPE_STOP.value
                or job.state != LifecycleState.RUNNING.value
                or _parent_execution_mode(job) != "profile-jobrun-stop"
            ):
                return False
            try:
                ProfileJobRunStopJob.model_validate_parent(
                    ProfileJobRunStopJob.model_validate_json(
                        canonical_message(read_row_column(job, "payload"))
                    ).model_dump(mode="json")
                )
            except TypeError, ValueError:
                return False
            return True


def _one_shot_stop_awaits_continuation(job: Job) -> bool:
    """An accepted one-shot Stop still waiting on its prerequisite, not yet queued."""
    return (
        job.kind == WireAgentOperation.RECIPE_STOP.value
        and job.state == LifecycleState.RUNNING.value
        and _parent_execution_mode(job) == "one-shot-jobs"
        and getattr(read_row_column(job, "payload"), "phases", None) is None
    )

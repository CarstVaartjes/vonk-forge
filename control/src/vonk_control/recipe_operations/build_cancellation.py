"""Build cancellation for digest-bound recipe operations."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.build_import import RecipeBuildCleanupRequest
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.reason_codes.recipes import RecipeBuildCode
from vonk_control import agent_operation_states
from vonk_control.admission_locking import admission_attempts, admission_wait_exhausted
from vonk_control.conditional_update import conditional_update
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import controller_recipe_document
from vonk_control.lifecycle.agent_operation import AgentOperationAdapter
from vonk_control.lifecycle.evidence import BookkeepingReason, retire_as_unknown
from vonk_control.lifecycle.recipe_operation import RecipeOperationAdapter
from vonk_control.lifecycle.types import Outcome
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.fleet import AgentNode
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.optimistic import optimistic_lock_timeout
from vonk_control.owner_liveness import OwnerKind, issued_for
from vonk_control.prebuilt_images import prebuilt_reference
from vonk_control.recipe_builds.cancellation import (
    BuildConsumerError,
    build_cancellation,
    current_build_consumers,
    read_build_intent,
    request_build_cancellation,
)
from vonk_control.recipe_operations.errors import (
    RecipeBuildOwnershipBusy,
    RecipeRequestInvalid,
)
from vonk_control.recipe_operations.lifecycle_contract import (
    RecipeOperationCancellationResult,
)
from vonk_control.recipe_operations.observation_helpers import _aware
from vonk_control.recipe_operations.progress import (
    _parent_force_rebuild,
    _parent_identity,
)
from vonk_control.recovery_policy import RECOVERY
from vonk_control.stored.states import RecipeBuildState
from vonk_control.strict_json import serialize_json_value

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


def _request_and_reobserve_build_cancellation(
    session: Session,
    build: RecipeBuild,
    job: Job,
    *,
    actor: str,
    request_id: str,
    reason: str,
    now: datetime,
) -> RecipeOperationCancellationResult:
    """Fence build cancellation with a Job version CAS, then re-observe consumers."""

    cancellation = request_build_cancellation(
        job,
        actor=actor,
        request_id=request_id,
        reason=reason,
        now=_aware(now),
    )
    # The Job version CAS fences the accepted cancellation intent;
    # re-observe consumers before mutating the unversioned build.
    session.flush()
    try:
        reobserved = current_build_consumers(session, build)
    except BuildConsumerError as error:
        raise RecipeBuildOwnershipBusy(f"{error.code}: {error}") from error
    if reobserved:
        raise RecipeBuildOwnershipBusy(
            f"{RecipeBuildCode.CONSUMER_BUSY}: accepted consumers changed; retry cancellation",
            reason=WaitReason.SCOPE_CHANGED,
        )
    return cancellation


class BuildCancellationMixin:
    def _cancel_build(
        self,
        job_id: str,
        *,
        actor: str,
        request_id: str,
        reason: str,
        only_if_unneeded: bool = False,
    ) -> bool:
        service = typing_cast("RecipeOperationService", self)
        refused: RecipeBuildOwnershipBusy | None = None
        for _attempt in admission_attempts():
            try:
                return service._cancel_current_build(
                    job_id,
                    actor=actor,
                    request_id=request_id,
                    reason=reason,
                    only_if_unneeded=only_if_unneeded,
                )
            except RecipeBuildOwnershipBusy as error:
                refused = error
                if admission_wait_exhausted(error):
                    break
        assert refused is not None
        raise refused

    def _cancel_current_build(
        self,
        job_id: str,
        *,
        actor: str,
        request_id: str,
        reason: str,
        only_if_unneeded: bool,
    ) -> bool:
        """One cancellation attempt; a lock held by another writer is retried."""
        service = typing_cast("RecipeOperationService", self)

        try:
            return service._cancel_current_build_locked(
                job_id,
                actor=actor,
                request_id=request_id,
                reason=reason,
                only_if_unneeded=only_if_unneeded,
            )
        except StaleDataError as error:
            raise RecipeBuildOwnershipBusy(
                f"{RecipeBuildCode.CONSUMER_BUSY}: build ownership is changing; retry cancellation",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            ) from error
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) not in {
                "55P03",
                "40P01",
                "40001",
                "57014",
            }:
                raise
            raise RecipeBuildOwnershipBusy(
                f"{RecipeBuildCode.CONSUMER_BUSY}: build ownership is changing; retry cancellation",
                reason=WaitReason.OBSERVATION_UNAVAILABLE,
            ) from error

    def _cancel_prebuilt_build(
        self,
        job_id: str,
        *,
        actor: str,
        request_id: str,
        reason: str,
        only_if_unneeded: bool,
    ) -> bool:
        """Cancel a Controller pull; nothing on a Spark needs cleaning up.

        An in-flight pull finds its job no longer running and discards its
        result; its partial file is removed by the importer.
        """
        service = typing_cast("RecipeOperationService", self)
        now = service._clock()
        with service._sessions.begin() as session:
            optimistic_lock_timeout(session)
            job = session.get(Job, job_id)
            if job is None or job.state == LifecycleState.CANCELLED.value:
                return False
            if job.state not in job_states.LIVE:
                # A cancel always completes: a build that already ended has
                # nothing left to cancel.
                return False
            build_id = _parent_identity(job, "owner_id")
            build = session.get(RecipeBuild, build_id) if build_id is not None else None
            if build is None:
                # The build row this pull belongs to is gone: the pull has
                # nothing to import into, so its cancellation is completed
                # on the job alone and the damage is retired as unknown.
                retire_as_unknown(
                    "recipe.build-cancel",
                    job.id,
                    BookkeepingReason.ROW_INCOMPLETE,
                    "the build row of a prebuilt pull is missing",
                )
                cancellation = request_build_cancellation(
                    job,
                    actor=actor,
                    request_id=request_id,
                    reason=reason,
                    now=_aware(now),
                )
                RecipeOperationAdapter().cancelled(job, now)
                job.result = serialize_json_value(
                    cancellation.model_copy(
                        update={LifecycleState.CANCELLED.value: True}
                    )
                )
                return True
            previous = build_cancellation(job)
            if previous is None:
                if only_if_unneeded and read_build_intent(job).kind == "independent":
                    return False
                try:
                    consumers = current_build_consumers(session, build)
                except BuildConsumerError as error:
                    raise RecipeBuildOwnershipBusy(f"{error.code}: {error}") from error
                if consumers:
                    if only_if_unneeded:
                        return False
                    raise RecipeRequestInvalid(
                        f"{RecipeBuildCode.SHARED_CONSUMERS}: accepted preparation still needs this build; "
                        "cancel its parent intent first"
                    )
                cancellation = _request_and_reobserve_build_cancellation(
                    session,
                    build,
                    job,
                    actor=actor,
                    request_id=request_id,
                    reason=reason,
                    now=now,
                )
            else:
                cancellation = previous
            if build.state == RecipeBuildState.BUILDING.value:
                build.state = (
                    RecipeBuildState.SUCCEEDED.value
                    if _parent_force_rebuild(job) is True
                    else RecipeBuildState.FAILED.value
                )
            build.error = cancellation.reason
            build.updated_at = now
            RecipeOperationAdapter().cancelled(job, now)
            job.result = serialize_json_value(
                cancellation.model_copy(update={LifecycleState.CANCELLED.value: True})
            )
            return True

    def _cancel_current_build_locked(
        self,
        job_id: str,
        *,
        actor: str,
        request_id: str,
        reason: str,
        only_if_unneeded: bool,
    ) -> bool:
        # Use the claim/result lock order: node, parent job, operation, build.
        service = typing_cast("RecipeOperationService", self)
        with service._sessions() as session:
            hinted = session.get(Job, job_id)
            if (
                hinted is not None
                and hinted.kind == WireAgentOperation.RECIPE_BUILD.value
                and prebuilt_reference(hinted) is not None
            ):
                return service._cancel_prebuilt_build(
                    job_id,
                    actor=actor,
                    request_id=request_id,
                    reason=reason,
                    only_if_unneeded=only_if_unneeded,
                )
            if hinted is None or hinted.kind != WireAgentOperation.RECIPE_BUILD.value:
                return False
            if len(hinted.targets) != 1:
                retire_as_unknown(
                    "recipe.build-cancel",
                    hinted.id,
                    BookkeepingReason.PERSISTED_STATE_DAMAGED,
                    "the build job does not name exactly one builder",
                )
                return False
            node_id = hinted.targets[0]
        now = service._clock()
        with service._sessions.begin() as session:
            optimistic_lock_timeout(session)
            node = session.get(AgentNode, node_id)
            job = session.get(Job, job_id)
            if node is None or job is None or job.targets != [node_id]:
                retire_as_unknown(
                    "recipe.build-cancel",
                    job_id,
                    BookkeepingReason.EVIDENCE_MISMATCH,
                    "the build's builder or job changed under the cancellation",
                )
                return False
            if job.state == LifecycleState.CANCELLED.value:
                return False
            if job.state not in job_states.LIVE:
                return False
            children = tuple(
                session.scalars(
                    select(AgentOperation)
                    .where(AgentOperation.parent_job_id == job.id)
                    .order_by(AgentOperation.id)
                )
            )
            if len(children) != 1 or children[0].node_id != node_id:
                retire_as_unknown(
                    "recipe.build-cancel",
                    job_id,
                    BookkeepingReason.EVIDENCE_MISMATCH,
                    "the build job's order does not match its builder",
                )
                return False
            child = children[0]
            build_owner = _parent_identity(job, "owner_id")
            # A lock held by another writer (SQLSTATE 55P03) reaches
            # ``_cancel_current_build``, which reports it for a bounded retry.
            build = (
                session.get(RecipeBuild, build_owner)
                if build_owner is not None
                else None
            )
            if build is None or build.builder_node_id != node_id:
                retire_as_unknown(
                    "recipe.build-cancel",
                    job_id,
                    BookkeepingReason.EVIDENCE_MISMATCH,
                    "the build row is missing or names another builder",
                )
                return False
            read_build_state = build.state
            read_build_updated_at = build.updated_at
            previous = build_cancellation(job)
            if previous is None:
                if only_if_unneeded and read_build_intent(job).kind == "independent":
                    return False
                try:
                    consumers = current_build_consumers(session, build)
                except BuildConsumerError as error:
                    raise RecipeBuildOwnershipBusy(f"{error.code}: {error}") from error
                if consumers:
                    if only_if_unneeded:
                        return False
                    raise RecipeRequestInvalid(
                        f"{RecipeBuildCode.SHARED_CONSUMERS}: accepted preparation still needs this build; "
                        "cancel its parent intent first"
                    )
                cancellation = _request_and_reobserve_build_cancellation(
                    session,
                    build,
                    job,
                    actor=actor,
                    request_id=request_id,
                    reason=reason,
                    now=now,
                )
            else:
                cancellation = previous
            # As with a failed replacement, cancellation keeps the last verified
            # image. Explicit cache removal independently invalidates its bytes.
            next_build_state = (
                (
                    RecipeBuildState.SUCCEEDED.value
                    if _parent_force_rebuild(job) is True
                    else RecipeBuildState.FAILED.value
                )
                if read_build_state == RecipeBuildState.BUILDING.value
                else read_build_state
            )
            build_id = build.id
            build_input_sha256 = build.build_input_sha256
            updated_build = conditional_update(
                session,
                update(RecipeBuild)
                .where(
                    RecipeBuild.id == build_id,
                    RecipeBuild.state == read_build_state,
                    RecipeBuild.updated_at == read_build_updated_at,
                )
                .values(
                    state=next_build_state,
                    error=cancellation.reason,
                    updated_at=now,
                ),
            )
            if not updated_build:
                raise RecipeBuildOwnershipBusy(
                    "recipe build changed while recording cancellation"
                )
            # An unissued order left nothing on the Spark, and a retired Spark
            # can never run a cleanup: either way the build ends here.
            if child.current_attempt == 0 or node.revoked_at is not None:
                if (
                    child.state not in agent_operation_states.FINISHED
                    and not conditional_update(
                        session,
                        update(AgentOperation)
                        .where(
                            AgentOperation.id == child.id,
                            AgentOperation.state == child.state,
                            AgentOperation.current_attempt == child.current_attempt,
                            AgentOperation.updated_at == child.updated_at,
                        )
                        .values(updated_at=child.updated_at),
                    )
                ):
                    raise RecipeBuildOwnershipBusy(
                        "build order changed while recording cancellation"
                    )
                AgentOperationAdapter(session).record_outcome(
                    child, None, job, Outcome.CANCELLED, now
                )
                RecipeOperationAdapter().cancelled(job, now)
                job.result = serialize_json_value(
                    cancellation.model_copy(
                        update={LifecycleState.CANCELLED.value: True}
                    )
                )
                service._release_cancelled_build(session, build_id, now)
                return True
            cleanup_key = _next_cleanup_key(session, build_id, child.id, _aware(now))
            if cleanup_key is None:
                return False
            payload = RecipeBuildCleanupRequest(
                build_id=build_id, operation_id=child.id
            )
            service._queue_in_session(
                session,
                kind=WireAgentOperation.RECIPE_BUILD_CLEANUP.value,
                owner_kind="recipe-build",
                owner_id=build_id,
                plan_digest=build_input_sha256,
                actor=actor,
                request_id=cleanup_key,
                node_payloads=((node_id, serialize_json_value(payload)),),
                authority_digest=build_input_sha256,
                now=now,
                job_context={
                    "build_cancellation": controller_recipe_document(cancellation)
                },
            )
        service._agent_jobs.notify_available()
        return True

    def _release_cancelled_build(
        self, session: Session, build_id: str, now: datetime
    ) -> None:
        service = typing_cast("RecipeOperationService", self)
        remaining = session.scalar(
            select(Job.id)
            .where(
                Job.kind == WireAgentOperation.RECIPE_BUILD.value,
                issued_for(OwnerKind.RECIPE_BUILD, build_id),
                Job.state.in_(job_states.LIVE),
            )
            .limit(1)
        )
        if remaining is None:
            service._release(session, "recipe-build", build_id, now)


def _cleanup_key(operation_id: str, ordinal: int) -> str:
    """The request identity of a build order's ``ordinal``-th cleanup.

    The first keeps the original key, so a cleanup issued before an upgrade is
    adopted rather than issued twice.
    """

    suffix = f":{ordinal}" if ordinal else ""
    name = f"vonk:build-cleanup:{operation_id}{suffix}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def _next_cleanup_key(
    session: Session, owner_id: str, operation_id: str, now: datetime
) -> str | None:
    """The key of the cleanup to issue now; ``None`` while one is in flight or due later.

    A cleanup in flight is waited for. One that ended or parked without ending
    the build (it could not confirm the build quiescent) is re-planned under the
    next ordinal, on the bounded retry clock: a cancelled build is never parked.
    """

    issued = {
        job.request_id: job
        for job in session.scalars(
            select(Job).where(
                Job.kind == WireAgentOperation.RECIPE_BUILD_CLEANUP.value,
                Job.owner_id == owner_id,
            )
        )
    }
    # One more ordinal than issued cleanups always reaches an unused key.
    ordinal = next(
        candidate
        for candidate in range(len(issued) + 1)
        if _cleanup_key(operation_id, candidate) not in issued
    )
    key = _cleanup_key(operation_id, ordinal)
    if ordinal == 0:
        return key
    previous = issued[_cleanup_key(operation_id, ordinal - 1)]
    if previous.state in job_states.words(
        LifecycleState.QUEUED, LifecycleState.RUNNING
    ):
        return None
    due = RECOVERY.next_attempt(
        operation_id, ordinal, _aware(previous.updated_at), ongoing_intent=True
    )
    return key if due is not None and now >= due else None

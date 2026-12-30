"""Retry of a failed recipe build: the build request re-runs its stored plan."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_control.conditional_update import conditional_update
from vonk_control.jobs.documents import RecipeBuildIntent
from vonk_control.lifecycle.evidence import Damaged, Residue, read_or_rebuild
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.recipe_builds.cancellation import build_cancellation
from vonk_control.recipe_builds.common import (
    RecipeBuildAdmissionBusy,
    RecipeBuildPlan,
)
from vonk_control.recipe_operations.errors import RecipeRequestInvalid, RecipeRetryLater
from vonk_control.recipe_operations.execution_contract import (
    build_plan_document,
    parse_stored_build_plan,
)
from vonk_control.recipe_operations.progress import _parent_identity
from vonk_control.stored.rows import read_row_column

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


class RetryMixin:
    def _retry_build_in_session(
        self,
        session: Session,
        previous: Job,
        *,
        actor: str,
        request_id: str,
        now: datetime,
        intent: RecipeBuildIntent,
    ) -> Job:
        service = typing_cast("RecipeOperationService", self)
        if previous.state != LifecycleState.FAILED.value:
            raise RecipeRequestInvalid("recipe build is not retryable")
        if build_cancellation(previous) is not None:
            raise RecipeRequestInvalid("cancelled recipe build intent is not retryable")
        if service._builds is None:
            raise RecipeRetryLater("recipe build service is unavailable")
        owner_id = _parent_identity(previous, "owner_id")
        build = session.get(RecipeBuild, owner_id) if owner_id is not None else None
        if (
            owner_id is None
            or build is None
            or build.state != LifecycleState.FAILED.value
        ):
            raise RecipeRequestInvalid("recipe build is not retryable")
        read_build_state = build.state
        read_build_updated_at = build.updated_at
        active = next(
            (
                job
                for job in session.scalars(
                    select(Job)
                    .where(Job.kind == WireAgentOperation.RECIPE_BUILD.value)
                    .order_by(Job.id)
                )
                if job.id != previous.id
                and job.state
                in {LifecycleState.QUEUED.value, LifecycleState.RUNNING.value}
                and isinstance(read_row_column(job, "payload"), Mapping)
                and _parent_identity(job, "owner_id") == owner_id
            ),
            None,
        )
        if active is not None:
            # A retry is already in flight: this request adopts it.
            return active

        def plan_from(document: object) -> RecipeBuildPlan | Damaged:
            payload = build_plan_document(document)
            parsed_payload = parse_stored_build_plan(payload)
            if (
                payload.get("build_id") != owner_id
                or payload.get("build_input_sha256") != build.build_input_sha256
            ):
                return Damaged("stored build plan names another build")
            return RecipeBuildPlan(
                build_id=owner_id,
                recipe_revision_id=parsed_payload.recipe_revision_id,
                recipe_content_sha256=parsed_payload.recipe_content_sha256,
                builder_node_id=build.builder_node_id,
                source_bundle_sha256=parsed_payload.source_bundle_sha256,
                build_input_sha256=build.build_input_sha256,
                agent_payload=payload,
            )

        def rebuild() -> RecipeBuildPlan | None:
            # The build order the previous attempt carried is the plan it ran.
            child = session.scalar(
                select(AgentOperation)
                .where(AgentOperation.parent_job_id == previous.id)
                .order_by(AgentOperation.id)
                .limit(1)
            )
            if child is None:
                return None
            recovered = plan_from(read_row_column(child, "payload"))
            if isinstance(recovered, Damaged):
                return None
            build.plan = recovered.agent_payload
            return recovered

        loaded = read_or_rebuild(
            kind="recipe.build-plan",
            subject=owner_id,
            read=lambda: plan_from(read_row_column(build, "plan")),
            rebuild=rebuild,
        )
        if isinstance(loaded, Residue):
            raise RecipeRetryLater(
                "stored recipe build plan is unreadable; it is recorded and the next "
                "build request re-plans it"
            )
        plan = loaded
        if not conditional_update(
            session,
            update(RecipeBuild)
            .where(
                RecipeBuild.id == build.id,
                RecipeBuild.state == read_build_state,
                RecipeBuild.updated_at == read_build_updated_at,
            )
            .values(updated_at=read_build_updated_at),
        ):
            raise RecipeBuildAdmissionBusy
        service._release(session, "recipe-build", owner_id, now)
        return service._start_build_in_session(
            session,
            build,
            plan,
            actor=actor,
            request_id=request_id,
            now=now,
            intent=intent,
        )

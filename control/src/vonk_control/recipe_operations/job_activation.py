"""Job activation for digest-bound recipe operations."""

from __future__ import annotations

import hashlib
import uuid
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import select

from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
)
from vonk_agent_protocol.outcome import (
    InvalidRequestError,
    SecurityRefusalError,
    UnknownOutcomeError,
)
from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.admission_locking import (
    ConstraintReplay,
    admission_attempts,
    admission_wait_exhausted,
)
from vonk_control.jobs.documents import (
    RecipeJobActivateParent,
    controller_recipe_document,
)
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.recipe_operations.errors import (
    RecipeRequestInvalid,
    RecipeRetryLater,
    retry_later_unless_deterministic,
)
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    parse_stored_run_plan,
    run_plan_document,
)
from vonk_control.recipe_operations.interfaces import (
    RecipeOperationView,
    new_recipe_job,
)
from vonk_control.recipe_operations.lifecycle_contract import JOB_ACTIVATION
from vonk_control.recipe_operations.observation_helpers import _active_recipe_revision
from vonk_control.recipe_operations.progress import _catalog_recipe
from vonk_control.recipe_operations.results import _validated_result
from vonk_control.runs.admission import RunPlan
from vonk_control.runs.admission import require_admissible as require_run_admissible
from vonk_control.runs.admission import (
    require_same_execution as require_same_run_execution,
)
from vonk_control.runs.states import transition_rank, transition_run
from vonk_control.stored.rows import read_row_column
from vonk_control.stored.states import RouteHold
from vonk_control.strict_json import serialize_json_value

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


class JobActivationMixin:
    def _activate_job_run_once(
        self,
        plan: RunPlan,
        *,
        plan_digest: str,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None,
        profile_application_id: str | None,
    ) -> RecipeOperationView:
        service = typing_cast("RecipeOperationService", self)
        if plan_digest != plan.plan_digest:
            raise RecipeRequestInvalid(
                "reviewed plan digest does not match the submitted plan",
                reason=InvalidRequestReason.CONFLICT,
            )
        reviewed = plan
        existing = service._idempotent(
            request_id,
            JOB_ACTIVATION,
            None,
            installation_id=plan.installation_id,
        )
        if existing is not None:
            return existing
        now = service._clock()
        with service._sessions.begin() as session:
            replay = service._idempotent_in_session(
                session,
                request_id,
                JOB_ACTIVATION,
                None,
                installation_id=plan.installation_id,
            )
            if replay is not None:
                return replay
            # The load's own memory and port promise is this activation's
            # capacity: scope the re-plan to it, exactly as a serving start
            # does, or the promise is charged against the run it is for.
            plan = service._run_admission.plan_run(
                plan.installation_id,
                plan.alias,
                now=now,
                _session=session,
                profile_application_id=profile_application_id,
            )
            require_run_admissible(plan)
            require_same_run_execution(reviewed, plan)
            installation = session.get(RecipeInstallation, plan.installation_id)
            revision = (
                _active_recipe_revision(session, installation.recipe_revision_id)
                if installation is not None
                else None
            )
            recipe = None
            if revision is not None:
                try:  # noqa: SIM105 -- contextlib.suppress would re-add a malformed-value-becomes-absent guard finding
                    recipe = _catalog_recipe(read_row_column(revision, "document"))
                except TypeError, ValueError:
                    pass
            adapters = (
                [interface.adapter for interface in recipe.interfaces]
                if recipe is not None
                else []
            )
            artifact_adapters = {
                "audio-job",
                "video-job",
                "image-job",
                "mesh-job",
                "artifact-job",
            }
            if recipe is None:
                raise RecipeRetryLater("artifact recipe observation is unavailable")
            if len(adapters) != 1 or adapters[0] not in artifact_adapters:
                raise RecipeRetryLater("artifact adapter observation is unavailable")
            try:
                run_id = service._run_admission.accept_run_in_session(
                    session,
                    plan,
                    actor=actor,
                    now=now,
                    profile_application_id=profile_application_id,
                    workload_intent_ordinal=workload_intent_ordinal,
                )
            except SecurityRefusalError, InvalidRequestError, UnknownOutcomeError:
                raise
            except (RuntimeError, ValueError, TypeError, OSError) as error:
                raise retry_later_unless_deterministic(
                    "run admission", error
                ) from error
            run = session.get(RecipeRun, run_id)
            assert run is not None
            assert revision is not None
            transition_run(
                run,
                RunState.RUNNING,
                now=now,
                route=RouteState.WITHDRAWN,
                route_hold=RouteHold.JOB_RUN,
            )
            # The run row was written by this very transaction: its plan must
            # accept the one-shot mode before anything can commit it.
            try:
                updated_plan = parse_stored_run_plan(
                    read_row_column(run, "plan")
                ).model_copy(update={"execution_mode": "one-shot-jobs"})
                run.plan = run_plan_document(updated_plan)
            except RecipeExecutionContractError as error:
                raise RecipeRetryLater("stored run plan is invalid") from error
            nodes = tuple(
                session.scalars(
                    select(RunNode)
                    .where(RunNode.run_id == run_id)
                    .order_by(RunNode.rank)
                )
            )
            for node in nodes:
                transition_rank(node, RunState.RUNNING, now=now)
            targets = sorted(node.node_id for node in nodes)
            # A standalone activation takes the next intent and fences older
            # work; a run-switch child carries its parent's exact ordinal.
            workload_intent_ordinal = service._admit_workload_intent(
                session,
                kind=JOB_ACTIVATION,
                targets=targets,
                workload_intent_ordinal=workload_intent_ordinal,
                now=now,
            )
            payload = {
                "schema_version": 1,
                "owner_kind": "run",
                "owner_id": run_id,
                "plan_digest": run.plan_digest,
                "execution_mode": "one-shot-jobs",
                "workload_intent_ordinal": workload_intent_ordinal,
            }
            if profile_application_id is not None:
                payload["profile_application_id"] = profile_application_id
            job = new_recipe_job(
                id=str(uuid.uuid4()),
                request_id=request_id,
                kind=JOB_ACTIVATION,
                state=LifecycleState.SUCCEEDED.value,
                actor=actor,
                authority_revision=revision.content_digest or "",
                targets=targets,
                payload_digest=hashlib.sha256(canonical_message(payload)).hexdigest(),
                payload=controller_recipe_document(
                    RecipeJobActivateParent.model_validate_json(
                        canonical_message(payload)
                    )
                ),
                result=serialize_json_value(
                    _validated_result(JOB_ACTIVATION, {"activated": True})
                ),
                created_at=now,
                updated_at=now,
            )
            job = service._insert_job(session, job)
            session.flush()
            return service._view(job)

    def activate_job_run(
        self,
        plan: RunPlan,
        *,
        plan_digest: str,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None = None,
        profile_application_id: str | None = None,
    ) -> RecipeOperationView:
        """Reserve an installed artifact recipe without starting a service container.

        A profile load's run-switch passes its bound workload intent and its
        application, exactly as it does for a serving start.
        """
        service = typing_cast("RecipeOperationService", self)
        refused: UnknownOutcomeError | None = None
        for _attempt in admission_attempts():
            try:
                return service._activate_job_run_once(
                    plan,
                    plan_digest=plan_digest,
                    actor=actor,
                    request_id=request_id,
                    workload_intent_ordinal=workload_intent_ordinal,
                    profile_application_id=profile_application_id,
                )
            except ConstraintReplay as duplicate:
                return duplicate.replay(
                    lambda: service._idempotent(
                        request_id,
                        JOB_ACTIVATION,
                        None,
                        installation_id=plan.installation_id,
                    )
                )
            except UnknownOutcomeError as error:
                refused = error
                if admission_wait_exhausted(error):
                    break
        assert refused is not None
        raise refused

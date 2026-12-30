"""Installation preparation for digest-bound recipe operations."""

from __future__ import annotations

from collections.abc import Callable, Collection
from datetime import datetime
from typing import TYPE_CHECKING
from typing import cast as typing_cast

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation as WireAgentOperation
from vonk_agent_protocol.compiled_execution_plan import (
    CompiledExecutionPlan as WireCompiledExecutionPlan,
)
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.outcome import (
    InvalidRequestError,
    SecurityRefusalError,
    UnknownOutcomeError,
)
from vonk_agent_protocol.reason_codes.admission import InstallAdmissionCode
from vonk_agent_protocol.state_machines import InstallationNodeState, InstallationState
from vonk_control.admission_locking import admission_attempts, admission_wait_exhausted
from vonk_control.conditional_update import conditional_update
from vonk_control.failures.classification import error_detail
from vonk_control.install_admission.contracts import InstallPlan
from vonk_control.install_admission.validation import (
    require_admissible as require_install_admissible,
)
from vonk_control.install_admission.validation import (
    require_same_execution as require_same_install_execution,
)
from vonk_control.lifecycle.evidence import (
    BookkeepingReason,
    Damaged,
    Residue,
    read_or_rebuild,
    retire_as_unknown,
)
from vonk_control.models.execution import InstallationNode, RecipeInstallation
from vonk_control.models.jobs import Job
from vonk_control.recipe_operations.errors import (
    RecipeRetryLater,
    retry_later_unless_deterministic,
)
from vonk_control.recipe_operations.execution_contract import (
    RecipeExecutionContractError,
    parse_stored_installation_plan,
)
from vonk_control.recipe_operations.interfaces import RecipeOperationView
from vonk_control.recipe_operations.observation_helpers import (
    _active_recipe_revision,
    wait_for_installation_upkeep,
)
from vonk_control.recipe_operations.optimistic_writes import is_optimistic_conflict
from vonk_control.recipe_operations.progress import _parent_intent
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import serialize_json_value

if TYPE_CHECKING:
    from vonk_control.recipe_operations.service import RecipeOperationService


class InstallationPreparationMixin:
    def preview_install(
        self,
        mapping_id: str,
        recipe_build_id: str | None,
        *,
        profile_application_id: str | None = None,
    ) -> InstallPlan:
        service = typing_cast("RecipeOperationService", self)
        return service._install_admission.plan_install(
            mapping_id,
            recipe_build_id,
            now=service._clock(),
            profile_application_id=profile_application_id,
        )

    def prepare_installation(
        self,
        plan: InstallPlan,
        *,
        actor: str,
        profile_application_id: str | None = None,
        workload_intent_ordinal: int | None = None,
    ) -> str:
        service = typing_cast("RecipeOperationService", self)
        last_error: UnknownOutcomeError = RecipeRetryLater(
            "installation preparation observation exhausted"
        )
        for _attempt in admission_attempts():
            try:
                return service._prepare_installation_once(
                    plan,
                    actor=actor,
                    profile_application_id=profile_application_id,
                    workload_intent_ordinal=workload_intent_ordinal,
                )
            except UnknownOutcomeError as error:
                if service._install_preparation is not None:
                    try:
                        service._install_preparation(
                            plan,
                            actor,
                            f"{plan.plan_digest}:{profile_application_id}:{workload_intent_ordinal}",
                        )
                    except InvalidRequestError as refused:
                        # The install was waiting; a preparation whose identity
                        # conflicts with this plan's build is answered by a fresh
                        # plan, so it stays a wait.  Any other refusal is definite.
                        if refused.typed_reason is not InvalidRequestReason.CONFLICT:
                            raise
                        raise RecipeRetryLater(
                            "installation preparation waits for a fresh plan: "
                            + error_detail(refused),
                            reason=WaitReason.STALE_PLAN,
                        ) from refused
                last_error = error
                if admission_wait_exhausted(error):
                    break
        raise last_error

    def _prepare_installation_once(
        self,
        plan: InstallPlan,
        *,
        actor: str,
        profile_application_id: str | None = None,
        workload_intent_ordinal: int | None = None,
    ) -> str:
        """Persist an admitted installation without starting Spark work.

        Run/Switch has to compile and persist the exact launch document before
        it copies model/image bytes to a target.  The regular ``install``
        method intentionally queues the agent child immediately, so this
        small lifecycle primitive stops at the durable Controller boundary.
        Reusing a matching installation makes the phase safe to replay after a
        process crash between the database commit and high-level progress
        checkpoint.
        """
        service = typing_cast("RecipeOperationService", self)
        reviewed = plan
        plan = service._install_admission.plan_install(
            plan.mapping_id,
            plan.recipe_build_id,
            now=service._clock(),
            profile_application_id=profile_application_id,
        )

        if not plan.allowed and {
            reason.code for node in plan.nodes for reason in node.blockers
        } <= {InstallAdmissionCode.INSUFFICIENT_DISK}:
            # The exact plan an earlier attempt already persisted holds its own
            # disk claim; counting that claim against itself must not stop
            # this attempt adopting it.
            try:
                with service._sessions.begin() as session:
                    adopted = service._prepared_installation_id(
                        session, plan, planned_only=True, adopt_at=service._clock()
                    )
            except OperationalError as error:
                if not is_optimistic_conflict(error):
                    raise
                raise RecipeRetryLater(
                    "recipe installation changed while adopting",
                    reason=WaitReason.SCOPE_CHANGED,
                ) from error
            if adopted is not None:
                return adopted
        if not plan.allowed:
            service._request_install_storage(plan)
            require_install_admissible(plan)
        require_same_install_execution(reviewed, plan)
        now = service._clock()
        try:
            with service._sessions.begin() as session:
                existing_id = service._prepared_installation_id(
                    session, plan, adopt_at=now
                )
        except OperationalError as error:
            if not is_optimistic_conflict(error):
                raise
            raise RecipeRetryLater(
                "recipe installation changed while adopting",
                reason=WaitReason.SCOPE_CHANGED,
            ) from error
        if existing_id is not None:
            return existing_id
        try:
            service._install_admission.refresh_install_receipts(
                plan, now=now, profile_application_id=profile_application_id
            )
        except SecurityRefusalError, InvalidRequestError, UnknownOutcomeError:
            raise
        except (RuntimeError, ValueError, TypeError, OSError) as error:
            raise retry_later_unless_deterministic(
                "install receipt refresh", error
            ) from error
        try:
            with service._sessions.begin() as session:
                existing_id = service._prepared_installation_id(
                    session, plan, adopt_at=now
                )
                if existing_id is not None:
                    return existing_id
                try:
                    installation_id = (
                        service._install_admission.accept_install_in_session(
                            session,
                            plan,
                            actor=actor,
                            now=now,
                            profile_application_id=profile_application_id,
                            workload_intent_ordinal=workload_intent_ordinal,
                        )
                    )
                except SecurityRefusalError, InvalidRequestError, UnknownOutcomeError:
                    raise
                except (RuntimeError, ValueError, TypeError, OSError) as error:
                    raise retry_later_unless_deterministic(
                        "install admission", error
                    ) from error
                installation = session.get(RecipeInstallation, installation_id)
                if installation is None:
                    raise RecipeRetryLater("installation evidence is unavailable")
                # The row was written by this very transaction: its plan must carry
                # the compiled documents before anything can commit it.
                try:
                    stored_plan = parse_stored_installation_plan(
                        read_row_column(installation, "plan")
                    )
                except RecipeExecutionContractError as error:
                    raise RecipeRetryLater(
                        "compiled execution plan was not persisted"
                    ) from error
                if not stored_plan.compiled_execution_plans:
                    raise RecipeRetryLater("compiled execution plan was not persisted")
                return installation_id
        except OperationalError as error:
            if not is_optimistic_conflict(error):
                raise
            raise RecipeRetryLater(
                "recipe installation changed while preparing",
                reason=WaitReason.SCOPE_CHANGED,
            ) from error

    @staticmethod
    def _prepared_installation_id(
        session: Session,
        plan: InstallPlan,
        *,
        planned_only: bool = False,
        adopt_at: datetime,
    ) -> str | None:
        """The newest installation already prepared for this exact plan.

        Adopting a still-planned row locks it and stamps ``adopt_at`` as its
        last touch, so the residue sweep's release (which refuses a row touched
        within the adoption window, under the same lock) cannot abandon a plan
        a retry has just taken.

        An installation whose stored plan cannot be read is no preparation: it is
        retired as unknown and skipped, so the next acceptance prepares a fresh,
        readable one (the damaged row is left to space-driven cleanup).
        """

        candidates = session.scalars(
            select(RecipeInstallation)
            .where(
                RecipeInstallation.mapping_id == plan.mapping_id,
                RecipeInstallation.mapping_generation == plan.mapping_generation,
                RecipeInstallation.recipe_build_id == plan.recipe_build_id,
                RecipeInstallation.plan_digest == plan.plan_digest,
                RecipeInstallation.state.in_(
                    (InstallationState.PLANNED,)
                    if planned_only
                    else (
                        InstallationState.PLANNED,
                        InstallationState.INSTALLING,
                        InstallationState.PARTIAL,
                        InstallationState.INSTALLED,
                    )
                ),
            )
            .order_by(RecipeInstallation.created_at.desc())
        )
        for existing in candidates:

            def read(candidate: RecipeInstallation = existing) -> bool | Damaged:
                stored = parse_stored_installation_plan(
                    read_row_column(candidate, "plan")
                )
                if not stored.compiled_execution_plans:
                    return Damaged("stored installation has no compiled plan")
                return True

            if (
                read_or_rebuild(
                    kind="recipe.installation-plan", subject=existing.id, read=read
                )
                is True
            ):
                if existing.state == InstallationState.PLANNED:
                    updated = conditional_update(
                        session,
                        update(RecipeInstallation)
                        .where(
                            RecipeInstallation.id == existing.id,
                            RecipeInstallation.state == existing.state,
                        )
                        .values(updated_at=adopt_at),
                    )
                else:
                    updated = (
                        session.scalar(
                            select(RecipeInstallation.id).where(
                                RecipeInstallation.id == existing.id,
                                RecipeInstallation.state == existing.state,
                            )
                        )
                        is not None
                    )
                if not updated:
                    continue  # released or advanced meanwhile: not this preparation
                if existing.state == InstallationState.PLANNED:
                    session.expire(existing)
                return existing.id
        return None

    def _stored_compiled_plans(
        self,
        session: Session,
        installation: RecipeInstallation,
        node_ids: Collection[str],
        *,
        now: datetime,
    ) -> dict[str, WireCompiledExecutionPlan] | Residue:
        """The compiled launch documents an installation was accepted with.

        A stored plan that does not parse (or does not cover the ranks) is
        re-planned from its mapping and build; the result is evidence only when
        it carries the installation's own plan digest.  Otherwise the damage is
        retired as unknown and the caller refuses the request, which the next
        prepare answers with a fresh installation.
        """
        service = typing_cast("RecipeOperationService", self)

        wanted = set(node_ids)

        def read() -> dict[str, WireCompiledExecutionPlan] | Damaged:
            plans = parse_stored_installation_plan(
                read_row_column(installation, "plan")
            ).compiled_execution_plans
            if not plans or not wanted <= set(plans):
                return Damaged("stored installation plan lacks compiled documents")
            return dict(plans)

        def rebuild() -> dict[str, WireCompiledExecutionPlan] | None:
            try:
                fresh = service._install_admission.plan_install(
                    installation.mapping_id,
                    installation.recipe_build_id,
                    now=now,
                    _session=session,
                )
            except RuntimeError, ValueError, KeyError:
                return None
            plans = fresh.compiled_plan_by_node
            if fresh.plan_digest != installation.plan_digest or not wanted <= set(
                plans
            ):
                return None
            installation.plan = serialize_json_value(fresh.stored_plan())
            installation.updated_at = now
            return plans

        return read_or_rebuild(
            kind="recipe.installation-plan",
            subject=installation.id,
            read=read,
            rebuild=rebuild,
        )

    def start_installation(
        self,
        installation_id: str,
        *,
        actor: str,
        request_id: str,
        workload_intent_ordinal: int | None = None,
        unattended_guard: Callable[[Session], None] | None = None,
    ) -> RecipeOperationView:
        """Queue the already prepared installation after target verification.

        An install nobody loaded (a held run's job submission reinstalling what
        its Spark lost) passes ``unattended_guard``: it joins the Spark's
        current workload intent, so it never fences a load, and any later load
        supersedes it.
        """
        service = typing_cast("RecipeOperationService", self)

        now = service._clock()
        try:
            with service._sessions.begin() as session:
                installation = session.get(RecipeInstallation, installation_id)
                if installation is None:
                    raise RecipeRetryLater("recipe installation is unavailable")
                read_installation_state = installation.state
                read_installation_updated_at = installation.updated_at
                plan_digest = installation.plan_digest
                existing = service._idempotent_in_session(
                    session,
                    request_id,
                    WireAgentOperation.RECIPE_INSTALL.value,
                    plan_digest,
                    owner_kind="installation",
                    owner_id=installation_id,
                )
                if existing is not None:
                    return existing
                wait_for_installation_upkeep(session, installation_id)
                receipt_missing = False
                if installation.state == InstallationState.INSTALLED:
                    completed = session.scalar(
                        select(Job)
                        .where(
                            Job.kind == WireAgentOperation.RECIPE_INSTALL.value,
                            Job.state == LifecycleState.SUCCEEDED.value,
                            Job.owner_id == installation_id,
                            Job.plan_digest == plan_digest,
                        )
                        .order_by(Job.updated_at.desc())
                        .limit(1)
                    )
                    if completed is not None:
                        return service._view(completed)
                    # Installed, but its receipt is gone: the effect is unknown, so
                    # the install is run again (it verifies bytes already present)
                    # instead of refusing the request.
                    retire_as_unknown(
                        "recipe.install-receipt",
                        installation_id,
                        BookkeepingReason.ROW_INCOMPLETE,
                        "installed installation has no successful install receipt",
                    )
                    receipt_missing = True
                active = session.scalar(
                    select(Job)
                    .where(
                        Job.kind == WireAgentOperation.RECIPE_INSTALL.value,
                        Job.state.in_(
                            (LifecycleState.QUEUED.value, LifecycleState.RUNNING.value)
                        ),
                        Job.owner_id == installation_id,
                        Job.plan_digest == plan_digest,
                    )
                    .order_by(Job.updated_at.desc(), Job.id)
                    .limit(1)
                )
                if active is not None:
                    if (
                        workload_intent_ordinal is not None
                        and _parent_intent(active) != workload_intent_ordinal
                    ):
                        raise RecipeRetryLater(
                            "prior installation intent requires exact observation before replacement"
                        )
                    return service._view(active)
                if not receipt_missing and installation.state not in {
                    InstallationState.PLANNED,
                    InstallationState.PARTIAL,
                    InstallationState.FAILED,
                    InstallationState.INSTALLING,
                }:
                    raise RecipeRetryLater("recipe installation is not launchable")
                nodes = tuple(
                    session.scalars(
                        select(InstallationNode)
                        .where(InstallationNode.installation_id == installation_id)
                        .order_by(InstallationNode.rank, InstallationNode.node_id)
                    )
                )
                raw_plans = service._stored_compiled_plans(
                    session, installation, [node.node_id for node in nodes], now=now
                )
                if isinstance(raw_plans, Residue) or not nodes:
                    raise RecipeRetryLater(
                        "stored installation plan is unreadable; it is recorded and the "
                        "next preparation installs afresh"
                    )
                revision = _active_recipe_revision(
                    session, installation.recipe_revision_id
                )
                if revision is None:
                    raise RecipeRetryLater("recipe revision is unavailable")
                authority_digest = revision.content_digest
                node_payloads = tuple(
                    (
                        node.node_id,
                        {
                            "installation_id": installation_id,
                            "plan_digest": plan_digest,
                            "expected_bytes": node.required_bytes,
                            "compiled_execution_plan": serialize_json_value(
                                raw_plans[node.node_id]
                            ),
                        },
                    )
                    for node in nodes
                )
                updated_installation = conditional_update(
                    session,
                    update(RecipeInstallation)
                    .where(
                        RecipeInstallation.id == installation_id,
                        RecipeInstallation.state == read_installation_state,
                        RecipeInstallation.updated_at == read_installation_updated_at,
                    )
                    .values(state=InstallationState.INSTALLING, updated_at=now),
                )
                if not updated_installation:
                    raise RecipeRetryLater(
                        "recipe installation changed while starting",
                        reason=WaitReason.SCOPE_CHANGED,
                    )
                for node in nodes:
                    updated_node = conditional_update(
                        session,
                        update(InstallationNode)
                        .where(
                            InstallationNode.id == node.id,
                            InstallationNode.state == node.state,
                        )
                        .values(state=InstallationNodeState.PLANNED, updated_at=now),
                    )
                    if not updated_node:
                        raise RecipeRetryLater(
                            "installation node changed while starting",
                            reason=WaitReason.SCOPE_CHANGED,
                        )
                session.expire(installation)
                for node in nodes:
                    session.expire(node)
                job = service._queue_in_session(
                    session,
                    kind=WireAgentOperation.RECIPE_INSTALL.value,
                    owner_kind="installation",
                    owner_id=installation_id,
                    plan_digest=plan_digest,
                    actor=actor,
                    request_id=request_id,
                    node_payloads=node_payloads,
                    authority_digest=authority_digest,
                    now=now,
                    workload_intent_ordinal=workload_intent_ordinal,
                    unattended_guard=unattended_guard,
                )
        except OperationalError as error:
            if not is_optimistic_conflict(error):
                raise
            raise RecipeRetryLater(
                "recipe installation changed while starting",
                reason=WaitReason.SCOPE_CHANGED,
            ) from error
        service._agent_jobs.notify_available()
        return service.get(job.id)

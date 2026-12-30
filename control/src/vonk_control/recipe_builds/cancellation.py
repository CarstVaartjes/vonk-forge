"""The lifecycle job owns cancellation of an exact build attempt."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from sqlalchemy import String, and_, cast, or_, select
from sqlalchemy.orm import Session
from vonk_forge_contracts import read_recipe

from vonk_agent_protocol.agent_words import Disposition, ProfileChildJobKind
from vonk_agent_protocol.lifecycle_vocabulary import (
    InvalidRequestReason,
    LifecycleState,
    WaitReason,
)
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.recipes import RecipeBuildCode
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.agent_jobs.predicates import _JsonFlagIsTrue
from vonk_control.categorized_errors import InvalidValue
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
)
from vonk_control.fleet_profile_contract.definitions import FleetProfileAssignment
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.fleet_profile_contract.vocabulary import (
    profile_switch_child_request_key,
)
from vonk_control.fleet_profiles import states as fleet_profile_states
from vonk_control.jobs import states as job_states
from vonk_control.jobs.documents import (
    AvailabilityJobPayload,
    RecipeBuildIntent,
    RunSwitchJobPayload,
)
from vonk_control.lifecycle.evidence import Residue
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.fleet import AgentNode, FleetProfileApplication
from vonk_control.models.jobs import Job
from vonk_control.recipe_operations.availability_intent import read_availability_intent
from vonk_control.recipe_operations.lifecycle_contract import (
    RecipeOperationCancellationResult,
    parse_recipe_lifecycle_result,
)
from vonk_control.run_switch_contract.operations import RunSwitchOperationResult
from vonk_control.run_switch_contract.plans import RunSwitchPlan
from vonk_control.runtime_image_preparation.contracts import RuntimeImageReceipt
from vonk_control.stored.rows import read_row_column
from vonk_control.strict_json import read_stored_model


def read_build_intent(job: Job) -> RecipeBuildIntent:
    try:
        if job.kind != "recipe.build.v1":
            raise InvalidValue(
                "build intent requires a build job",
                reason=InvalidRequestReason.INCOMPLETE,
            )
        return read_stored_model(
            RecipeBuildIntent,
            canonical_message(job.payload["build_intent"]),
            from_json=True,
        )
    except (KeyError, TypeError, ValueError) as error:
        raise BuildConsumerError(
            RecipeBuildCode.PRODUCER_INVALID,
            "accepted build producer intent is invalid",
        ) from error


class BuildConsumerError(UnknownOutcomeError, RuntimeError):
    """A build consumer that cannot be joined or kept yet.

    A busy consumer (``busy=True``: ownership is changing, cleanup must settle)
    is a wait.  Unreadable or changed consumer evidence is an unknown that is
    observed, never a wait on a live owner.  The one verdict is
    :attr:`disposition`.
    """

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    def __init__(self, code: str, detail: str, *, busy: bool = False):
        self.code = code
        self.disposition = Disposition.WAIT if busy else Disposition.OBSERVE
        super().__init__(detail)


def needs_container_build(plan: RunSwitchPlan, phase_index: int = 0) -> bool:
    return any(
        phase.kind == "prepare"
        and phase.subphase == "container-build"
        and phase.state == "planned"
        and phase.index >= phase_index
        for phase in plan.phases
    )


def verify_run_switch_build_dependency(
    session: Session,
    plan: RunSwitchPlan,
    *,
    phase_index: int = 0,
    allow_cancelling: bool = False,
) -> None:
    if needs_container_build(plan, phase_index):
        verify_build_dependency(
            session,
            recipe_revision_id=plan.recipe_revision_id,
            builder_node_id=plan.build.builder_node_id,
            build_input_sha256=plan.build.build_input_sha256,
            build_id=plan.build.build_id,
            allow_cancelling=allow_cancelling,
        )


def verify_availability_build_dependency(
    session: Session, payload: Mapping[str, object]
) -> None:
    runtime = payload.get("runtime")
    if not isinstance(runtime, Mapping):
        raise InvalidValue(
            "availability runtime identity is invalid",
            reason=InvalidRequestReason.MALFORMED,
            field="runtime",
        )
    builder = runtime.get("builder_node_id")
    digest = payload.get("build_input_sha256")
    if builder is None or digest is None:
        return
    revision = payload.get("recipe_revision_id")
    if (
        not isinstance(builder, str)
        or not isinstance(digest, str)
        or not isinstance(revision, str)
    ):
        raise InvalidValue(
            "availability build identity is invalid",
            reason=InvalidRequestReason.MALFORMED,
            field="runtime",
        )
    verify_build_dependency(
        session,
        recipe_revision_id=revision,
        builder_node_id=builder,
        build_input_sha256=digest,
    )


def _profile_build_dependencies(
    review: FleetProfilePreview,
) -> tuple[tuple[FleetProfileAssignment, str], ...]:
    changing = {
        item.assignment_id
        for item in review.assignments
        if item.current_state != item.desired_state
    }
    assignments = {item.id: item for item in review.resolved_assignments}
    return tuple(
        (assignments[item.assignment_id], item.runtime_image.build_id)
        for item in review.preparation_decisions
        if item.assignment_id in changing and item.runtime_image.build_id is not None
    )


def verify_profile_build_dependencies(
    session: Session, review: FleetProfilePreview
) -> None:
    """Protect accepted exact images even before a recovery child is materialized."""
    try:
        dependencies = _profile_build_dependencies(review)
        for assignment, build_id in sorted(dependencies, key=lambda item: item[1]):
            build = session.get(RecipeBuild, build_id)
            if build is None:
                raise InvalidValue(
                    "reviewed profile build is missing",
                    reason=InvalidRequestReason.NOT_FOUND,
                )
            verified = verify_build_dependency(
                session,
                recipe_revision_id=assignment.recipe_revision_id,
                builder_node_id=build.builder_node_id,
                build_input_sha256=build.build_input_sha256,
                build_id=build_id,
            )
            if verified is None:
                raise InvalidValue("reviewed profile build disappeared")
    except (KeyError, TypeError, ValueError) as error:
        raise BuildConsumerError(
            RecipeBuildCode.CONSUMER_INVALID,
            "reviewed profile build identity is invalid",
        ) from error


def verify_build_dependency(
    session: Session,
    *,
    recipe_revision_id: str | None,
    builder_node_id: str | None,
    build_input_sha256: str | None,
    build_id: str | None = None,
    allow_cancelling: bool = False,
) -> RecipeBuild | None:
    """Check accepted dependency identity against the build's cancellation fence.

    Consumer publication and Run/Switch detachment are lock-free: the cancel
    reconciler re-observes ``current_build_consumers`` after recording its
    intent, so no ``RecipeBuild`` row lock is taken here.  A not-yet-resolved
    builder has no existing execution to depend on; its selection transaction
    calls this again before publishing the exact identity.
    """
    if builder_node_id is None or build_input_sha256 is None:
        return None
    statement = select(RecipeBuild)
    if build_id is not None:
        statement = statement.where(RecipeBuild.id == build_id)
    else:
        statement = statement.where(
            RecipeBuild.recipe_revision_id == recipe_revision_id,
            RecipeBuild.builder_node_id == builder_node_id,
            RecipeBuild.build_input_sha256 == build_input_sha256,
        )
    build = session.scalar(statement.execution_options(populate_existing=True))
    if build is None:
        return None
    if (
        build.builder_node_id != builder_node_id
        or build.build_input_sha256 != build_input_sha256
    ):
        raise BuildConsumerError(
            RecipeBuildCode.CONSUMER_INVALID, "accepted build consumer identity changed"
        )
    # Detachment removes demand; pending cleanup must not prevent it. New
    # consumers retain the default refusal and cannot join a cancelling child.
    if allow_cancelling:
        return build
    cancelling = session.scalar(
        select(Job).where(
            Job.kind == "recipe.build.v1",
            Job.owner_id == build.id,
            Job.state.in_(job_states.LIVE),
            _JsonFlagIsTrue(Job.result, "cancel_requested").is_(True),
        )
    )
    if cancelling is not None:
        try:
            build_cancellation(cancelling)
        except (TypeError, ValueError) as error:
            raise BuildConsumerError(
                RecipeBuildCode.CONSUMER_INVALID,
                "build cancellation evidence is invalid",
            ) from error
        raise BuildConsumerError(
            RecipeBuildCode.CANCELLATION_PENDING,
            f"the Spark cleanup of cancelled build job {cancelling.id} must "
            "settle before joining this execution",
            busy=True,
        )
    return build


def _run_switch_names_build(job: Job, build: RecipeBuild) -> bool:
    """Whether a Run/Switch parent payload names ``build`` (SQL-equivalent)."""

    payload = read_row_column(job, "payload")
    if isinstance(payload, RunSwitchJobPayload):
        plan = payload.plan
        return build.id in {plan.recipe_build_id, plan.build.build_id}
    if not isinstance(payload, Residue):
        return False
    # Damaged rows keep the candidate identity the stored JSON names, so a
    # malformed consumer still blocks releasing an issued build.
    plan = job.payload.get("plan")
    if not isinstance(plan, Mapping):
        return False
    section = plan.get("build")
    return plan.get("recipe_build_id") == build.id or (
        isinstance(section, Mapping) and section.get("build_id") == build.id
    )


def _availability_names_build(job: Job, build: RecipeBuild) -> bool:
    """Whether an availability payload names ``build``'s exact builder input."""

    payload = read_row_column(job, "payload")
    if isinstance(payload, AvailabilityJobPayload):
        return (
            payload.runtime.builder_node_id == build.builder_node_id
            and payload.build_input_sha256 == build.build_input_sha256
        )
    if not isinstance(payload, Residue):
        return False
    runtime = job.payload.get("runtime")
    return (
        isinstance(runtime, Mapping)
        and runtime.get("builder_node_id") == build.builder_node_id
        and job.payload.get("build_input_sha256") == build.build_input_sha256
    )


def current_build_consumers(session: Session, build: RecipeBuild) -> tuple[str, ...]:
    """Derive dependencies from their accepted owners.

    Consumer publication and Run/Switch detachment use verify_build_dependency.
    A recorded cancel retains demand until the fenced parent ending commits.
    A malformed matching owner cannot authorize cancellation of its child.
    """
    candidates = session.scalars(
        select(Job)
        .where(
            or_(
                and_(
                    Job.kind == ProfileChildJobKind.RUN_SWITCH.value,
                    Job.state.in_(job_states.IN_FLIGHT),
                ),
                and_(
                    Job.kind == "recipe.image.availability.v2",
                    Job.state.in_(
                        job_states.words(
                            LifecycleState.QUEUED,
                            LifecycleState.RUNNING,
                            LifecycleState.BACKOFF,
                        )
                    ),
                ),
            )
        )
        .order_by(Job.id)
    )
    consumers = []
    for parent in candidates:
        run_switch = parent.kind == ProfileChildJobKind.RUN_SWITCH.value
        if run_switch and not _run_switch_names_build(parent, build):
            continue
        if not run_switch and not _availability_names_build(parent, build):
            continue
        try:
            current = (
                _run_switch_consumer(session, parent, build)
                if run_switch
                else _availability_consumer(parent, build)
            )
        except KeyError, TypeError, ValueError:
            current = None
        if current is None:
            # Unknown ownership never authorizes releasing an issued build: the
            # caller keeps it and the owner of the cancellation asks again.
            raise BuildConsumerError(
                RecipeBuildCode.CONSUMER_INVALID,
                "accepted build consumer evidence is invalid",
            )
        if current:
            consumers.append(parent.id)
    # Quoted identity containment is only a portable candidate filter. The
    # canonical document below decides ownership; unrelated malformed history
    # is not an admission barrier for this build.
    profiles = session.scalars(
        select(FleetProfileApplication)
        .where(
            FleetProfileApplication.state.in_(fleet_profile_states.LIVE),
            cast(FleetProfileApplication.plan["preparation_decisions"], String).like(
                f'%"{build.id}"%'
            ),
        )
        .order_by(FleetProfileApplication.id)
    )
    for application in profiles:
        try:
            current = _profile_consumer(session, application, build)
        except KeyError, TypeError, ValueError:
            current = None
        if current is None:
            raise BuildConsumerError(
                RecipeBuildCode.CONSUMER_INVALID,
                "accepted profile build evidence is invalid",
            )
        if current:
            consumers.append(application.id)
    return tuple(sorted(consumers))


def _profile_consumer(
    session: Session, application: FleetProfileApplication, build: RecipeBuild
) -> bool | None:
    """Whether the profile application still needs ``build``; ``None`` when its
    stored evidence does not agree (unknown ownership, to be observed again)."""

    review = read_stored_model(
        FleetProfilePreview, canonical_message(application.plan), from_json=True
    )
    progress = read_stored_model(
        FleetProfileApplicationProgress,
        canonical_message(application.progress),
        from_json=True,
    )
    if (
        review.profile_id != application.profile_id
        or review.profile_digest != application.profile_digest
        or review.plan_digest != application.plan_digest
        or progress.workload_intent_ordinal is None
    ):
        return None
    scope = {node_id for step in review.steps for node_id in step.node_ids}
    nodes = tuple(
        session.scalars(select(AgentNode).where(AgentNode.node_id.in_(scope)))
    )
    if len(nodes) != len(scope):
        return None
    if any(
        node.workload_intent_ordinal != progress.workload_intent_ordinal
        for node in nodes
    ):
        return False
    for assignment, build_id in _profile_build_dependencies(review):
        if build_id != build.id:
            continue
        adapter = progress.switch_adapter
        if adapter is None:
            return True
        for position, item in enumerate(adapter.queue):
            if item.kind not in {"run", "install"} or item.id != assignment.id:
                continue
            if position < adapter.position:
                continue
            child = session.scalar(
                select(Job).where(
                    Job.request_id
                    == profile_switch_child_request_key(
                        application.id, position, item.kind, item.id
                    )
                )
            )
            if child is None:
                return True
            child_plan = read_stored_model(
                RunSwitchPlan, canonical_message(child.payload["plan"]), from_json=True
            )
            child_progress = read_stored_model(
                RunSwitchOperationResult,
                canonical_message(child.result),
                from_json=True,
            )
            if (
                child.kind != ProfileChildJobKind.RUN_SWITCH.value
                or child_progress.profile_application_id != application.id
                or child_progress.workload_intent_ordinal
                != progress.workload_intent_ordinal
                or child_plan.recipe_revision_id != assignment.recipe_revision_id
                or {node.node_id for node in child_plan.spark_group.nodes}
                != {node.node_id for node in assignment.nodes}
                or child_plan.build.build_id != build.id
            ):
                return None
            # The exact committed child now owns this dependency. Its current
            # phase/cancellation is evaluated by _run_switch_consumer, including
            # a child committed before the profile checkpoint was written.
    return False


def _run_switch_consumer(
    session: Session, parent: Job, build: RecipeBuild
) -> bool | None:
    """Whether the Run/Switch still needs ``build``; ``None`` when unknown."""

    plan = read_stored_model(
        RunSwitchPlan, canonical_message(parent.payload["plan"]), from_json=True
    )
    progress = read_stored_model(
        RunSwitchOperationResult, canonical_message(parent.result), from_json=True
    )
    # The cancel intent is committed before detachment can acquire the build
    # boundary. Live parents retain demand until that fenced ending commits.
    ordinal = parent.payload["workload_intent_ordinal"]
    targets = tuple(node.node_id for node in plan.spark_group.nodes)
    if (
        type(ordinal) is not int
        or ordinal < 1
        or progress.workload_intent_ordinal != ordinal
        or set(targets) != set(parent.targets)
    ):
        return None
    nodes = tuple(
        session.scalars(select(AgentNode).where(AgentNode.node_id.in_(targets)))
    )
    if len(nodes) != len(targets):
        return None
    if any(node.workload_intent_ordinal != ordinal for node in nodes):
        return False
    if (
        plan.build.build_id != build.id
        or plan.recipe_build_id not in (None, build.id)
        or plan.build.build_input_sha256 != build.build_input_sha256
        or plan.build.builder_node_id != build.builder_node_id
    ):
        return None
    return needs_container_build(plan, progress.phase_index)


def _availability_consumer(parent: Job, build: RecipeBuild) -> bool | None:
    """Whether the availability operation still needs ``build``; ``None`` when unknown."""

    payload = parent.payload
    if payload.get("removed") is True or payload.get("removal_fence") is not None:
        return False
    read_availability_intent(payload["request"])
    recipe = payload["recipe"]
    if not isinstance(recipe, Mapping):
        return None
    read_recipe(recipe)
    runtime = payload["runtime"]
    if (
        not isinstance(runtime, Mapping)
        or runtime.get("build_input_sha256") != build.build_input_sha256
    ):
        return None
    image = payload.get("image_result")
    if image is not None:
        receipt = read_stored_model(
            RuntimeImageReceipt, canonical_message(image), from_json=True
        )
        if receipt.build_input_sha256 != build.build_input_sha256:
            return None
        return False
    return True


def build_cancellation(job: Job) -> RecipeOperationCancellationResult | None:
    if job.kind != "recipe.build.v1":
        raise InvalidValue(
            "build cancellation requires a build job",
            reason=InvalidRequestReason.INCOMPLETE,
        )
    if job.result is None:
        return None
    result = parse_recipe_lifecycle_result(job.kind, job.result)
    return result if isinstance(result, RecipeOperationCancellationResult) else None


def request_build_cancellation(
    job: Job, *, actor: str, request_id: str, reason: str, now: datetime
) -> RecipeOperationCancellationResult:
    """Record cancel intent on the caller's job, preserving the first request.

    The caller flushes the Job version CAS before re-observing build consumers.
    """

    previous = build_cancellation(job)
    if previous is not None:
        return previous
    result = RecipeOperationCancellationResult(
        cancel_requested=True,
        cancel_requested_at=now,
        cancel_request_id=request_id,
        cancel_actor=actor,
        reason=reason,
    )
    job.result = result.model_dump(mode="json")
    job.status_reason = reason
    job.updated_at = now
    job.version += 1
    return result

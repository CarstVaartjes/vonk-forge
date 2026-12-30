"""Advance."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import (
    TYPE_CHECKING,
)
from typing import cast as typing_cast

from sqlalchemy.orm import Session

from vonk_agent_protocol.agent_operations import AgentOperation
from vonk_agent_protocol.agent_words import (
    Disposition,
    ProfileChildPhase,
    ProfileEffectState,
    ProfileSwitchChildKind,
)
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState, WaitReason
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_control.admission_locking import admission_attempts
from vonk_control.bounded_json import require_integer
from vonk_control.content_identity import same_image
from vonk_control.distribution_executor.receipts import _ChildView
from vonk_control.failures.classification import disposition, is_definite
from vonk_control.fleet_profiles.capacity import accepted_profile_runtime_image
from vonk_control.jobs import states as job_states
from vonk_control.lifecycle.evidence import BookkeepingReason
from vonk_control.lifecycle.run_switch import KEEP as _KEEP_REASON
from vonk_control.lifecycle.run_switch import LIVE_STATES as _LIVE_STATES
from vonk_control.lifecycle.types import Effect as _LifecycleEffect
from vonk_control.lifecycle.types import State as _LifecycleState
from vonk_control.models.jobs import Job
from vonk_control.operations.blockers import BlockingOperation, make_blocker
from vonk_control.optimistic import Stale, transition
from vonk_control.preparation_contract import RuntimeImageIdentity
from vonk_control.recipe_builds.cancellation import needs_container_build
from vonk_control.recipe_builds.common import RecipeBuildAdmissionBusy
from vonk_control.recipe_operations.interfaces import RecipeOperationView
from vonk_control.run_switch_contract.identity import RunSwitchCancellation
from vonk_control.run_switch_contract.journal import JournalRepairDisposition
from vonk_control.run_switch_contract.operations import (
    RunSwitchOperation,
    RunSwitchOperationResult,
)
from vonk_control.run_switch_contract.phase_results import (
    RunSwitchDistributionChildResult,
)
from vonk_control.run_switch_contract.plans import RunSwitchPlan
from vonk_control.run_switch_contract.progress_view import (
    RECOVERY_STALL_WINDOW,
    _complete_operation_progress,
    _complete_phase_progress,
    _merge_progress_evidence,
)
from vonk_control.run_switch_journal_repair.observation import (
    try_repair_zero_transfer_journal,
)
from vonk_control.run_switch_operations.artifact_validation import (
    _validate_artifact_execution,
)
from vonk_control.run_switch_operations.constants import (
    _OBSERVING,
    _OPERATION_KINDS,
    _TERMINAL_STATES,
    _is_artifact_phase,
)
from vonk_control.run_switch_operations.contracts import ScopeIntentStatus
from vonk_control.run_switch_operations.endings_helpers import _reject_invalid_operation
from vonk_control.run_switch_operations.errors import (
    RunSwitchOperationConflict,
    RunSwitchRetryLater,
    _RunSwitchBuildParentChanged,
)
from vonk_control.run_switch_operations.identity_helpers import _string_or_none
from vonk_control.run_switch_operations.image_receipts import (
    _build_receipt_in_session,
    _plan_target_node_ids,
)
from vonk_control.run_switch_operations.observation_helpers import (
    _established_effect,
    _established_start_effect,
    _established_stop_effect,
    _start_still_progressing,
)
from vonk_control.run_switch_operations.observation_window import (
    checkpoint_deadline,
    observation_owners,
)
from vonk_control.run_switch_operations.ownership import (
    _checkpoint_matches,
    _complete_cancellation,
    _lock_current_build_parent,
)
from vonk_control.run_switch_operations.planning_helpers import (
    _aware,
    _now,
    _ruling_start_deadline,
    _run_switch_payload,
    _scope_intent_status,
    _stored_job_plan,
)
from vonk_control.run_switch_operations.provider import _ADAPTER
from vonk_control.run_switch_operations.result_helpers import (
    _bound_workload_intent,
    _child_failure_code,
    _child_failure_kind,
    _child_progress_payload,
    _child_result,
    _phase_result,
    _progress_damaged,
    _read_progress,
    _recover_progress,
    _without_observation_time,
)
from vonk_control.run_switch_operations.results import _persisted_result
from vonk_control.stored.rows import read_row_column
from vonk_control.waits.persisted import schedule_wait, wait_due
from vonk_control.waits.stall_window import stall_deadline

if TYPE_CHECKING:
    from vonk_control.run_switch_operations.service import RunSwitchOperationService


@dataclass(frozen=True)
class _CheckpointSeed:
    plan: RunSwitchPlan
    progress: RunSwitchOperationResult
    phase_index: int
    item_index: int
    child_id: str | None
    expected_image: RuntimeImageIdentity | None
    actor: str
    request_key: str


class AdvanceMixin:
    def _advance(self, operation_id: str) -> bool:
        service = typing_cast("RunSwitchOperationService", self)
        now = _now(service._clock)

        repair = try_repair_zero_transfer_journal(service._sessions, operation_id, now)
        if repair != JournalRepairDisposition.NOT_APPLICABLE:
            # Repair dispatches nothing. The next ordinary turn observes the
            # same child; ambiguous evidence retains its raw journal and scope.
            return repair in {
                JournalRepairDisposition.REPAIRED,
                JournalRepairDisposition.ENDED,
            }

        # A deferred build detachment re-enters the same fenced cancel path,
        # before child observation can end the parent through the lifecycle core.
        # A busy boundary leaves only the durable intent and releases all locks;
        # the worker's bounded polling retries it without a Stop of shared work.
        def inspect_initial(
            session: Session,
        ) -> tuple[bool, bool, RunSwitchCancellation | None]:
            snapshot = session.get(Job, operation_id)
            plan = _stored_job_plan(snapshot) if snapshot is not None else None
            progress = (
                _read_progress(read_row_column(snapshot, "result"))
                if snapshot is not None
                else None
            )
            cancellation = progress.cancellation if progress is not None else None
            settled = False
            if (
                snapshot is not None
                and snapshot.state in _LIVE_STATES
                and plan is not None
                and progress is not None
                and not _progress_damaged(read_row_column(snapshot, "result"))
            ):
                skip_owners = cancellation is not None or (
                    progress.profile_application_id is not None
                    and plan.action == ProfileSwitchChildKind.STOP
                )
                owners = None if skip_owners else observation_owners(snapshot, progress)
                if service._settle_checkpoint_observation(
                    session, snapshot, progress, now, owners
                ) or service._settle_stop_observation(
                    session, snapshot, plan, progress, now, owners
                ):
                    settled = True
            detach_build = (
                snapshot is not None
                and snapshot.state in _LIVE_STATES
                and plan is not None
                and progress is not None
                and needs_container_build(plan, progress.phase_index)
            )
            return settled, detach_build, cancellation

        initial = transition(service._sessions, inspect_initial)
        if isinstance(initial, Stale):
            return False
        settled, detach_build, cancellation = initial.value
        if settled:
            return True
        if detach_build and cancellation is not None:
            for _attempt in admission_attempts():
                try:
                    service.cancel(
                        operation_id,
                        actor=cancellation.actor,
                        request_key=cancellation.request_key,
                        reason=cancellation.reason,
                    )
                except RunSwitchRetryLater:
                    # The failed transaction has closed before bounded backoff.
                    continue
                return True
            return False
        if service._expire_distribution_observation(operation_id, now):
            return True
        if service._refresh_blocked_plan(operation_id, now):
            return True

        def prepare_checkpoint(session: Session) -> bool | _CheckpointSeed:
            job = session.get(Job, operation_id)
            if job is None or job.kind not in _OPERATION_KINDS:
                return True
            if job.state not in job_states.words(
                LifecycleState.QUEUED,
                LifecycleState.RUNNING,
                LifecycleState.OBSERVING,
            ):
                return False
            plan = _stored_job_plan(job)
            if plan is None:
                _reject_invalid_operation(
                    job, "run-switch persisted plan is invalid", now
                )
                return True
            if _progress_damaged(read_row_column(job, "result")):
                parent = _run_switch_payload(job)
                if parent is None:
                    _reject_invalid_operation(
                        job, BookkeepingReason.PERSISTED_STATE_DAMAGED, now
                    )
                else:
                    progress = _recover_progress(job, parent.progress, parent.plan)
                    job.result = _persisted_result(progress)
                    job.status_reason = BookkeepingReason.PERSISTED_STATE_DAMAGED
                    schedule_wait(job, now)
                    job.updated_at = now
                    job.version += 1
                return True
            progress = _read_progress(read_row_column(job, "result"))
            phase = (
                plan.phases[progress.phase_index]
                if progress.phase_index < len(plan.phases)
                else None
            )
            if (
                phase is not None
                and phase.kind
                in {
                    ProfileChildPhase.PREPARE,
                    ProfileChildPhase.TRANSFER,
                    ProfileChildPhase.VERIFY,
                }
                and progress.recovery_deadline_at is None
            ):
                # One stall window owns unattended transfer and observation:
                # measured progress restarts it (``_merge_progress_evidence``);
                # changing symptoms and restarting cannot.
                progress.recovery_deadline_at = stall_deadline(
                    now, None, RECOVERY_STALL_WINDOW
                )
                job.result = _persisted_result(progress)
                job.version += 1
            intent_status = _scope_intent_status(session, job)
            if intent_status == ScopeIntentStatus.INVALID:
                service._mark_failed(
                    job,
                    "run-switch workload authority or Spark scope is invalid",
                    now=now,
                    progress=progress,
                )
                return True
            if intent_status == ScopeIntentStatus.MISSING_TARGET:
                service._schedule_checkpoint_retry(
                    job, progress, RunSwitchCode.TARGET_NOT_ACTIVE, now
                )
                return True
            if intent_status == ScopeIntentStatus.WAITING:
                pending_due = job.next_action_at
                if (
                    job.state in job_states.words(LifecycleState.OBSERVING)
                    and pending_due is not None
                    and now < _aware(pending_due)
                ):
                    return False
                progress.observation_deadline_at = checkpoint_deadline(
                    job, progress, now
                )
                _ADAPTER.retry(
                    job,
                    progress,
                    RunSwitchCode.TARGET_NOT_ACTIVE,
                    now,
                    visible=_OBSERVING,
                    record_reason=True,
                    describe=lambda due: (
                        "Waiting for a target Spark to return to active state; "
                        f"next check at {due.isoformat()}"
                    ),
                )
                job.result = _persisted_result(progress)
                job.updated_at = now
                job.version += 1
                return True
            if intent_status == ScopeIntentStatus.SUPERSEDED:
                _ADAPTER.cancelled(
                    job,
                    progress,
                    now,
                    reason=(
                        f"{RunSwitchCode.SUPERSEDED}: the logical order was cancelled by "
                        "a later authorized Spark intent; issued effects still "
                        "require their own cancellation receipts"
                    ),
                    effect=_LifecycleEffect.UNKNOWN,
                )
                job.result = _persisted_result(progress)
                job.updated_at = now
                job.version += 1
                return True
            if (
                job.next_action_at is None
                and job.state in job_states.words(LifecycleState.OBSERVING)
                and not progress.child_operation_id
                and progress.phase != "final_verify"
            ):
                # A wait with no clock: rules 1 and 3 retry it, never leaving it
                # for a person.
                _ADAPTER.heal(job, progress, now)
                job.result = _persisted_result(progress)
                job.version += 1
                return True
            observation_due = wait_due(job)
            if (
                observation_due is not None
                and now < _aware(observation_due)
                # A cancel in flight looks at its child on every pass, so it ends
                # as soon as the child does; only the stop attempts are spaced
                # (by the core), never the observation.
                and not progress.cancellation
            ):
                return False
            raw_phase_index = progress.phase_index
            raw_item_index = progress.item_index
            child_id = progress.child_operation_id
            if job.state in job_states.words(LifecycleState.OBSERVING):
                if not child_id:
                    # Final verification observes an existing run and route;
                    # reopening this checkpoint cannot issue a new workload.
                    # A due automatic wait (an inactive target Spark that has
                    # returned, a background preparation, a backoff) resumes
                    # the exact checkpoint: no child is outstanding, and the
                    # phase key is unchanged, so re-entry is idempotent.
                    # Newer intent was checked above, and the persisted start
                    # deadline remains immutable.
                    if progress.phase != "final_verify" and not (
                        job.state in job_states.words(LifecycleState.OBSERVING)
                        and observation_due is not None
                    ):
                        return False
                    _ADAPTER.project(
                        job,
                        None,
                        now,
                        state=_LifecycleState.RUNNING,
                        reason=_KEEP_REASON
                        if progress.phase == "final_verify"
                        else None,
                    )
                    job.version += 1
                else:
                    # Only observe the already-issued child. No new effect is
                    # authorized by reopening this parent's observation checkpoint.
                    _ADAPTER.project(job, None, now, state=_LifecycleState.RUNNING)
                    job.version += 1
            if progress.cancellation and child_id is None:
                _complete_cancellation(job, progress, now)
                return True
            expected_image = None
            profile_application_id = _string_or_none(progress.profile_application_id)
            if (
                profile_application_id is not None
                and plan.recipe_revision_id is not None
                and plan.action != "stop"
            ):
                try:
                    expected_image = accepted_profile_runtime_image(
                        session,
                        profile_application_id,
                        plan.recipe_revision_id,
                        _plan_target_node_ids(plan),
                    )
                except ValueError as error:
                    service._mark_failed(job, str(error), now=now, progress=progress)
                    return True
            phase_index = raw_phase_index
            item_index = raw_item_index
            if phase_index >= len(plan.phases):
                progress = _complete_operation_progress(plan, progress)
                _ADAPTER.succeed(job, progress, now)
                job.result = _persisted_result(progress)
                job.updated_at = now
                job.version += 1
                return True
            return _CheckpointSeed(
                plan=plan,
                progress=progress,
                phase_index=phase_index,
                item_index=item_index,
                child_id=child_id,
                expected_image=expected_image,
                actor=job.actor,
                request_key=job.request_id,
            )

        prepared = transition(service._sessions, prepare_checkpoint)
        if isinstance(prepared, Stale):
            return False
        if not isinstance(prepared.value, _CheckpointSeed):
            return prepared.value
        seed = prepared.value
        plan = seed.plan
        progress = seed.progress
        phase_index = seed.phase_index
        item_index = seed.item_index
        child_id = seed.child_id
        expected_image = seed.expected_image
        checkpoint_actor = seed.actor
        checkpoint_request_key = seed.request_key
        checkpoint_plan = plan
        checkpoint_cancellation = progress.cancellation
        checkpoint_phase = plan.phases[phase_index]
        is_build_checkpoint = (
            checkpoint_phase.kind,
            checkpoint_phase.subphase,
            checkpoint_phase.state,
        ) == ("prepare", "container-build", "planned")
        checkpoint_ordinal = (
            _bound_workload_intent(progress) if is_build_checkpoint else 0
        )

        def checkpoint_job(session: Session) -> Job | None:
            if not is_build_checkpoint:
                return session.get(Job, operation_id)
            try:
                return _lock_current_build_parent(
                    session,
                    plan=checkpoint_plan,
                    phase_index=phase_index,
                    item_index=item_index,
                    actor=checkpoint_actor,
                    request_key=checkpoint_request_key,
                    ordinal=checkpoint_ordinal,
                    child_id=child_id,
                    cancellation=checkpoint_cancellation,
                )
            except _RunSwitchBuildParentChanged, RecipeBuildAdmissionBusy:
                return None

        def fail(
            reason: str,
            *,
            failure_code: str | None = None,
            replan: bool = False,
            clear_child: bool = False,
            definite: bool = False,
            cause: BaseException | None = None,
        ) -> None:
            service._fail(
                operation_id,
                reason,
                definite=definite,
                replan=replan,
                checkpoint=(phase_index, item_index, child_id),
                failure_code=failure_code,
                checkpoint_guard=checkpoint_job,
                clear_child=clear_child,
                cause=cause,
            )

        if child_id is not None:
            try:
                child = service._get_child_operation(child_id)
            except KeyError:
                fail("run-switch child operation disappeared", clear_child=True)
                return True
            if child is None:
                fail("run-switch child operation disappeared", clear_child=True)
                return True
            if child.state == ProfileEffectState.UNKNOWN:
                fail("run-switch child observation is unavailable", clear_child=True)
                return True
            if child.state in {
                LifecycleState.QUEUED.value,
                LifecycleState.RUNNING.value,
            }:
                child_progress = _child_progress_payload(child)

                def decide(session: Session) -> bool:
                    job = checkpoint_job(session)
                    if job is None:
                        return False
                    original = _read_progress(read_row_column(job, "result"))
                    progress = original.model_copy(deep=True)
                    if not _checkpoint_matches(
                        job, progress, phase_index, item_index, child_id
                    ):
                        return False
                    persisted_plan = _stored_job_plan(job)
                    if persisted_plan is None:
                        _reject_invalid_operation(
                            job, "run-switch persisted plan is invalid", now
                        )
                        return True
                    persisted_phase_index = require_integer(
                        progress.phase_index, "phase index"
                    )
                    persisted_phase = (
                        persisted_plan.phases[persisted_phase_index]
                        if persisted_phase_index < len(persisted_plan.phases)
                        else persisted_plan.phases[-1]
                    )
                    _merge_progress_evidence(
                        progress,
                        persisted_plan,
                        persisted_phase,
                        child_progress,
                        now,
                    )
                    progress.phase = persisted_phase.kind
                    progress.subphase = persisted_phase.subphase
                    if persisted_phase.kind == "start":
                        progress.start_deadline = (
                            _ruling_start_deadline(session.get(Job, child_id), now)
                            or progress.start_deadline
                        )
                    if progress.cancellation:
                        # A cancel is driven, not waited for: the child is stopped
                        # when it can be and observed at the core's bounded rate,
                        # and the cancel ends within the stop budget either way.
                        if service._cancel_with_session(
                            session, job, progress, now, tick=True
                        ):
                            job.result = _persisted_result(progress)
                            job.updated_at = now
                            job.version += 1
                            return True
                        return False
                    progress.observation_deadline_at = checkpoint_deadline(
                        job, progress, now
                    )
                    retry_due_at = (
                        child.retry_due_at
                        if isinstance(child, RecipeOperationView | _ChildView)
                        else None
                    )
                    if isinstance(retry_due_at, datetime):
                        schedule_wait(job, _aware(retry_due_at))
                    else:
                        schedule_wait(job, None)
                    due = job.next_action_at
                    if due is not None:
                        schedule_wait(
                            job,
                            min(
                                due,
                                progress.observation_deadline_at,
                            ),
                        )
                    if (
                        isinstance(child, _ChildView)
                        and isinstance(child.result, RunSwitchDistributionChildResult)
                        and any(
                            member.state == ProfileEffectState.UNKNOWN
                            for member in child.result.members
                        )
                    ):
                        progress.retry_reason = RunSwitchCode.EFFECT_UNCERTAIN
                    elif progress.retry_reason == RunSwitchCode.EFFECT_UNCERTAIN:
                        progress.retry_reason = None
                    child_reason = child_progress.status_reason or child_progress.reason
                    status_reason = (
                        child_reason[:512] if isinstance(child_reason, str) else None
                    )
                    if (
                        progress.final_verify_started_at is None
                        and persisted_plan.issues_start
                    ):
                        status_reason = (
                            f"Waiting for dependency {child_id} "
                            f"({persisted_phase.kind}): {status_reason or child.state}; "
                            "resumes when its exact receipt is complete; recovery deadline "
                            f"{progress.observation_deadline_at.isoformat()}"
                        )[:512]
                    if (
                        job.state == LifecycleState.RUNNING.value
                        and job.status_reason == status_reason
                        and _without_observation_time(progress)
                        == _without_observation_time(original)
                    ):
                        return False
                    _ADAPTER.project(
                        job,
                        progress,
                        now,
                        state=_LifecycleState.RUNNING,
                        due=job.next_action_at,
                        reason=status_reason,
                        wait_blockers=[
                            make_blocker(
                                RunSwitchCode.EFFECT_UNCERTAIN
                                if progress.retry_reason
                                == RunSwitchCode.EFFECT_UNCERTAIN
                                else WaitReason.DEPENDENCY_PENDING,
                                status_reason or "Awaiting the exact child effect",
                                node_ids=job.targets,
                            ).model_copy(
                                update={
                                    "operation": BlockingOperation(
                                        id=child_id,
                                        kind=child.kind
                                        if isinstance(
                                            child,
                                            RecipeOperationView | RunSwitchOperation,
                                        )
                                        else AgentOperation.ARTIFACT_DISTRIBUTION.value,
                                    )
                                }
                            )
                        ],
                    )
                    job.result = _persisted_result(progress)
                    job.updated_at = now
                    job.version += 1
                    return True

                outcome = transition(service._sessions, decide)
                if isinstance(outcome, Stale):
                    return False
                return outcome.value
            if (
                child.state in _TERMINAL_STATES
                and child.state != LifecycleState.SUCCEEDED.value
            ):

                def cancel_terminal_child(session: Session) -> bool:
                    job = checkpoint_job(session)
                    current = (
                        _read_progress(read_row_column(job, "result"))
                        if job is not None
                        else RunSwitchOperationResult()
                    )
                    if (
                        job is not None
                        and _checkpoint_matches(
                            job, current, phase_index, item_index, child_id
                        )
                        and current.cancellation
                    ):
                        _complete_cancellation(job, current, now)
                        return True
                    return False

                outcome = transition(service._sessions, cancel_terminal_child)
                if isinstance(outcome, Stale):
                    return False
                if outcome.value:
                    return True
            if (
                child.state in job_states.words(LifecycleState.OBSERVING)
                and checkpoint_cancellation
            ):
                # A cancelled order needs no operator for an idempotent
                # transfer: nothing is running, so close its observed operations
                # (copied bytes stay on the Spark) and finish the cancellation
                # instead of waiting for an owner that has nothing to resume.
                def cancel_observing_child(session: Session) -> str:
                    job = checkpoint_job(session)
                    if job is None:
                        return "abort"
                    current = _read_progress(read_row_column(job, "result"))
                    if (
                        _checkpoint_matches(
                            job, current, phase_index, item_index, child_id
                        )
                        and current.cancellation
                        and service._abandon_idempotent_child(session, child_id, now)
                    ):
                        _complete_cancellation(job, current, now)
                        return "done"
                    return "continue"

                outcome = transition(service._sessions, cancel_observing_child)
                if isinstance(outcome, Stale):
                    return False
                if outcome.value == "abort":
                    return False
                if outcome.value == "done":
                    return True
            if (
                child.state not in _TERMINAL_STATES
                or child.state != LifecycleState.SUCCEEDED.value
            ):
                established = _established_start_effect(
                    service._lifecycle, plan.phases[phase_index], child
                ) or _established_stop_effect(
                    service._lifecycle, plan.phases[phase_index], child
                )
                if established is not None:
                    # The effect is established under current authority, so the
                    # ordinary success path records the checkpoint the missing
                    # acknowledgement would have produced.
                    assert isinstance(child, RecipeOperationView)
                    child = _established_effect(child, established)
                elif _start_still_progressing(
                    service._lifecycle, plan.phases[phase_index], child
                ):
                    return service._hold_start_observation(
                        operation_id,
                        child_id=child_id,
                        phase_index=phase_index,
                        item_index=item_index,
                    )
                elif child.state in job_states.words(LifecycleState.OBSERVING):
                    # The lifecycle child owns the uncertain effect. Keep its
                    # exact identity and capacity reservation instead of
                    # turning an agent restart into a terminal parent failure.
                    def observe_uncertain_child(session: Session) -> bool:
                        job = checkpoint_job(session)
                        if job is None:
                            return False
                        progress = _read_progress(read_row_column(job, "result"))
                        if not _checkpoint_matches(
                            job, progress, phase_index, item_index, child_id
                        ):
                            return False
                        child_reason = (
                            _child_progress_payload(child).status_reason
                            or "Lifecycle effect is uncertain; exact child remains pending"
                        )[:400]
                        progress.observation_deadline_at = checkpoint_deadline(
                            job, progress, now
                        )
                        _ADAPTER.retry(
                            job,
                            progress,
                            child_reason,
                            now,
                            visible=_OBSERVING,
                            record_reason=True,
                            describe=lambda due: (
                                f"{child_reason}; next exact observation at "
                                f"{due.isoformat()}"
                            ),
                        )
                        job.result = _persisted_result(progress)
                        job.updated_at = now
                        job.version += 1
                        return True

                    outcome = transition(service._sessions, observe_uncertain_child)
                    if isinstance(outcome, Stale):
                        return False
                    return outcome.value
                else:
                    reason = f"run-switch phase operation failed: {child.state if child else 'unknown'}"
                    evidence = _child_progress_payload(child)
                    detail = evidence.reason or evidence.status_reason
                    if isinstance(detail, str) and detail:
                        reason += ": " + detail[:384]
                    kind = _child_failure_kind(child)
                    # A transfer child (a model download is shared by every
                    # consumer of its set) can be ended by another consumer's
                    # cancel. This order did not cancel it: it asks again.
                    foreign_cancel = (
                        child.state == LifecycleState.CANCELLED.value
                        and not checkpoint_cancellation
                        and plan.phases[phase_index].kind
                        == ProfileChildPhase.TRANSFER.value
                    )
                    if (
                        disposition(kind) is Disposition.WAIT or foreign_cancel
                    ) and plan.phases[phase_index].kind not in {
                        ProfileChildPhase.STOP,
                        ProfileChildPhase.UNINSTALL,
                        ProfileChildPhase.START,
                    }:

                        def retry_foreign_cancel(session: Session) -> bool:
                            job = checkpoint_job(session)
                            if job is None:
                                return False
                            current = _read_progress(read_row_column(job, "result"))
                            if not _checkpoint_matches(
                                job, current, phase_index, item_index, child_id
                            ):
                                return False
                            current.child_operation_id = None
                            current.phase_retry_generation = (
                                require_integer(
                                    current.phase_retry_generation or 0,
                                    "phase retry generation",
                                )
                                + 1
                            )
                            service._schedule_checkpoint_retry(
                                job, current, reason, now
                            )
                            job.version += 1
                            return True

                        outcome = transition(service._sessions, retry_foreign_cancel)
                        if isinstance(outcome, Stale):
                            return False
                        return outcome.value
                    # An uncertain effect stays attached to its exact child;
                    # only a terminal temporary dependency is safe to resubmit.
                    # A deterministic failure (a workload that exited at start)
                    # ends here with its evidence: observing the same terminal
                    # child again can only repeat it until the window expires.
                    # A failed preparation child has ended even if its cached
                    # bytes are uncertain. End this attempt with its evidence;
                    # profile recovery re-plans under its existing repeat bound.
                    service._fail(
                        operation_id,
                        reason,
                        checkpoint=(phase_index, item_index, child_id),
                        failure_code=_child_failure_code(evidence),
                        child_evidence=evidence,
                        checkpoint_guard=checkpoint_job,
                        definite=is_definite(kind)
                        or (
                            child.state == LifecycleState.FAILED.value
                            and plan.phases[phase_index].kind
                            in {
                                ProfileChildPhase.PREPARE,
                                ProfileChildPhase.TRANSFER,
                                ProfileChildPhase.VERIFY,
                            }
                        ),
                        retryable=not is_definite(kind),
                    )
                    return True

            def advance_checkpoint(session: Session) -> bool:
                job = checkpoint_job(session)
                if job is None:
                    return False
                progress = _read_progress(read_row_column(job, "result"))
                if not _checkpoint_matches(
                    job, progress, phase_index, item_index, child_id
                ):
                    return False
                schedule_wait(job, None)
                progress.observation_deadline_at = None
                if progress.retry_reason == RunSwitchCode.EFFECT_UNCERTAIN:
                    progress.retry_reason = None
                job.status_reason = None
                current_phase_index = require_integer(
                    progress.phase_index, "phase index"
                )
                current_item_index = (
                    require_integer(progress.item_index, "item index") + 1
                )
                persisted_plan = _stored_job_plan(job)
                if persisted_plan is None:
                    _reject_invalid_operation(
                        job, "run-switch persisted plan is invalid", now
                    )
                    return True
                phase = persisted_plan.phases[current_phase_index]
                _merge_progress_evidence(
                    progress,
                    persisted_plan,
                    phase,
                    _child_progress_payload(child),
                    now,
                )
                # Preserve terminal child receipts for the following verify
                # phase. Byte/member projection alone cannot prove every
                # model object and the imported OCI identity reached the
                # target; the receipts are the durable handoff across a
                # restart.
                child_result = _child_result(child)
                child_receipts = (
                    child_result.evidence
                    if isinstance(child_result, RunSwitchDistributionChildResult)
                    else None
                )
                if isinstance(child_receipts, list):
                    results = list(progress.phase_results)
                    try:
                        results.extend(
                            _phase_result(receipt, phase=phase)
                            for receipt in child_receipts
                        )
                    except RunSwitchOperationConflict as error:
                        # Reconnect to the same effect. Receipt damage cannot
                        # authorize another destructive execution identity.
                        service._settle_invalid_receipt(
                            job,
                            error,
                            now,
                            reissue=True,
                        )
                        return True
                    progress.phase_results = results
                if phase.subphase == "container-build":
                    try:
                        receipt = _build_receipt_in_session(
                            session,
                            persisted_plan,
                            expected_image=expected_image,
                        )
                    except RunSwitchOperationConflict as error:
                        # The build's receipt is read from the Controller's own
                        # records, which may not be complete yet: observe it
                        # again without issuing the build a second time.
                        service._settle_invalid_receipt(job, error, now, reissue=False)
                        return True
                    results = list(progress.phase_results)
                    if not any(same_image(item, receipt) for item in results):
                        results.append(_phase_result(receipt, phase=phase))
                        progress.phase_results = results
                if _is_artifact_phase(phase.kind) or (
                    phase.kind == ProfileChildPhase.PREPARE
                    and phase.subphase == "runtime-image"
                ):
                    try:
                        _validate_artifact_execution(
                            persisted_plan,
                            phase,
                            child_result,
                            expected_image=expected_image,
                        )
                    except RunSwitchOperationConflict as error:
                        # Reconnect to the same effect. Receipt damage cannot
                        # authorize another destructive execution identity.
                        service._settle_invalid_receipt(
                            job,
                            error,
                            now,
                            reissue=True,
                        )
                        return True
                if (
                    child_receipts is None
                    and child_result is not None
                    and (
                        _is_artifact_phase(phase.kind)
                        or phase.subphase == "runtime-image"
                    )
                ):
                    try:
                        receipt = _phase_result(child_result, phase=phase)
                    except RunSwitchOperationConflict as error:
                        # Reconnect to the same effect. Receipt damage cannot
                        # authorize another destructive execution identity.
                        service._settle_invalid_receipt(
                            job,
                            error,
                            now,
                            reissue=True,
                        )
                        return True
                    progress.phase_results = [
                        *progress.phase_results,
                        receipt,
                    ]
                item_total = len(persisted_plan.stops) if phase.kind == "stop" else 1
                progress.child_operation_id = None
                if current_item_index >= item_total:
                    completed = list(progress.completed_phases)
                    completed.append(phase.kind)
                    progress.completed_phases = completed
                    _complete_phase_progress(progress, persisted_plan, phase)
                    progress.phase_index = current_phase_index + 1
                    progress.item_index = 0
                    progress.phase = (
                        persisted_plan.phases[current_phase_index + 1].kind
                        if current_phase_index + 1 < len(persisted_plan.phases)
                        else "final_verify"
                    )
                    progress.subphase = (
                        persisted_plan.phases[current_phase_index + 1].subphase
                        if current_phase_index + 1 < len(persisted_plan.phases)
                        else None
                    )
                else:
                    progress.item_index = current_item_index
                _ADAPTER.project(job, progress, now, state=_LifecycleState.RUNNING)
                job.result = _persisted_result(progress)
                job.updated_at = now
                job.version += 1
                if progress.cancellation:
                    _complete_cancellation(job, progress, now)
                return True

            outcome = transition(service._sessions, advance_checkpoint)
            if isinstance(outcome, Stale):
                return False
            return outcome.value
        return service._execute_checkpoint(
            operation_id, now, checkpoint_job, fail, expected_image
        )

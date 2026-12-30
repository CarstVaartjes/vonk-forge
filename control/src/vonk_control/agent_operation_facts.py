"""Facts about the Spark order (``AgentOperation``) that more than one module needs.

The kinds that may be re-issued blindly, the dpkg safety fence of an agent
upgrade, the launch budget a start declares, and the crash-loop slowdown of an
interrupted transfer.  They are owned here so that the Controller's queue
(``agent_jobs``) and the lifecycle adapter (``lifecycle.agent_operation``) read
one definition instead of two.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from vonk_agent_protocol.agent_operations import AgentFailureResult, AgentOperation
from vonk_agent_protocol.agent_words import FailureStage
from vonk_agent_protocol.contracts import AgentClaim
from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState
from vonk_agent_protocol.recipe_jobs import RecipeJobRunRequest, RecipeJobRunResult
from vonk_control import agent_operation_states
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation as StoredOperation
from vonk_control.models.operations import AgentOperationAttempt
from vonk_control.operations.progress import stored_progress
from vonk_control.stored.rows import read_row_column
from vonk_control.waits.stall_window import (
    last_progress_at,
    latest_progress,
    stall_deadline,
)

LIFECYCLE_RESTART_OPERATIONS = frozenset(
    {
        AgentOperation.RECIPE_INSTALL.value,
        AgentOperation.RECIPE_START.value,
        AgentOperation.RECIPE_STOP.value,
        AgentOperation.RECIPE_UNINSTALL.value,
        AgentOperation.RECIPE_RECONCILE.value,
    }
)


RESTART_REISSUE_OPERATIONS = LIFECYCLE_RESTART_OPERATIONS | frozenset(
    {
        AgentOperation.ARTIFACT_DISTRIBUTION.value,
        AgentOperation.RUNTIME_PREFLIGHT.value,
        AgentOperation.RECIPE_BUILD.value,
        AgentOperation.RECIPE_BUILD_CLEANUP.value,
    }
)


#: Consecutive interrupted attempts (an agent restart or a lapsed lease) that
#: copied no new bytes before the retry rate is relaxed. A transfer that
#: progresses between restarts is healthy recovery and is never slowed; an
#: order of any kind that dies without progress is a crash loop, which a
#: faster retry cannot help.
STALLED_INTERRUPTION_LIMIT = 3


STALLED_RETRY_BASE_SECONDS = 30


STALLED_RETRY_MAX_SECONDS = 600
#: How long a superseded order's cancellation is waited for before its effect is
#: ended unobserved, and so the budget a cancel of anything built on it (a profile
#: load) is given. It never bounds cleanup: a cleanup order
#: (``own_cleanup.CLEANUP_KINDS``) is never superseded, and a Stop of an order's
#: own container is granted by identity whatever time passed.
SUPERSEDED_CANCELLATION_SECONDS = 660


INTERRUPTION_CODES = frozenset(
    {"agent_restart_interrupted", "operation_outcome_uncertain"}
)


def completed_bytes(attempt: AgentOperationAttempt | None) -> int:
    value = None if attempt is None else (attempt.progress or {}).get("completed_bytes")
    return value if type(value) is int else 0


def advanced_bytes(
    operation: StoredOperation, attempt: AgentOperationAttempt | None
) -> bool:
    """Whether ``attempt`` copied more of an artifact than any earlier attempt."""

    session = object_session(operation)
    if (
        session is None
        or attempt is None
        or operation.kind != AgentOperation.ARTIFACT_DISTRIBUTION.value
    ):
        return False
    earlier = session.scalars(
        select(AgentOperationAttempt).where(
            AgentOperationAttempt.operation_id == operation.id,
            AgentOperationAttempt.attempt < attempt.attempt,
        )
    )
    return completed_bytes(attempt) > max(map(completed_bytes, earlier), default=0)


def stalled_interruptions(operation: StoredOperation) -> int:
    """Count trailing attempts that ended interrupted without progress.

    Every reissued kind counts, not only a transfer: a start whose attempts
    lapse one after another is the same crash loop (2026-10-16/17: five
    single-Spark starts reissued 45-47 times each inside their recovery hour).
    """

    session = object_session(operation)
    if session is None or operation.current_attempt < 1:
        return 0
    attempts = list(
        session.scalars(
            select(AgentOperationAttempt)
            .where(
                AgentOperationAttempt.operation_id == operation.id,
                AgentOperationAttempt.attempt <= operation.current_attempt,
            )
            .order_by(AgentOperationAttempt.attempt.desc())
            .limit(STALLED_RETRY_MAX_SECONDS // STALLED_RETRY_BASE_SECONDS + 2)
        )
    )
    stalled = 0
    for index, attempt in enumerate(attempts):
        result = attempt.result
        interrupted = agent_operation_states.attempt_is_observing(attempt) and (
            result is None or result.get("error_code") in INTERRUPTION_CODES
        )
        previous = attempts[index + 1] if index + 1 < len(attempts) else None
        if not interrupted or completed_bytes(attempt) > completed_bytes(previous):
            break
        stalled += 1
    return stalled


#: An ambiguous agent-package install can leave durable apt/dpkg recovery in
#: progress; an automatic re-dispatch never overlaps it.  A stable dispatch
#: contract, not a derivation from package-helper implementation timeouts.
# One request's uncertainty window, starting at its first failed observation:
# a stall window, never spent while its Spark is away (order_recovery_deadline).
AGENT_ORDER_RECOVERY_BUDGET = timedelta(hours=1)

AGENT_UPGRADE_RECOVERY_FENCE = timedelta(seconds=960)


def aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def operation_start_deadline(operation: StoredOperation) -> datetime | None:
    """Return the immutable start deadline a two-phase start bound, if any.

    Only a distributed start persists one, and it is the budget the start may not
    outlive.  It is the one clock that can bound a lapsed renewal: the lease is
    the thing being recovered, so it cannot also be the recovery budget.  An
    operation that binds none gets no allowance, because inventing a second clock
    would widen the fence without a fact to bound it.
    """

    payload = operation.payload if isinstance(operation.payload, Mapping) else {}  # pyright: ignore[reportUnnecessaryIsInstance]  # stored JSON may not have the shape its column type names
    value = payload.get("start_deadline")
    if not isinstance(value, str):
        return None
    try:
        deadline = datetime.fromisoformat(value)
    except ValueError:
        return None
    if deadline.tzinfo is None or deadline.utcoffset() is None:
        return None
    return deadline


#: How long a start may go without reported progress once it has passed its
#: accepted deadline: the agent's own stall window (the claim's observation
#: budget), so both sides end a stalled load at the same point.
START_STALL_WINDOW = timedelta(
    seconds=AgentClaim.model_fields["observation_budget_seconds"].default
)


def progressed_start_deadline(
    accepted: datetime, progressed: datetime | None, now: datetime
) -> datetime:
    """The accepted start deadline, extended by the start's reported progress.

    A start whose load keeps progressing is healthy however long it takes: the
    deadline is a full stall window past its last progress, and never earlier
    than the deadline it was accepted with.
    """

    accepted = aware(accepted)
    return stall_deadline(
        accepted - START_STALL_WINDOW,
        latest_progress(None, progressed, now=now),
        START_STALL_WINDOW,
    )


def start_deadline(
    operation: StoredOperation,
    attempt: AgentOperationAttempt | None,
    now: datetime,
) -> datetime | None:
    """The start deadline of ``operation`` as its current attempt's progress has it.

    Only the current attempt's progress counts: an earlier attempt that
    progressed and then failed cannot hold a later one open.
    """

    accepted = operation_start_deadline(operation)
    if accepted is None:
        return None
    current = (
        attempt
        if attempt is not None and attempt.attempt == operation.current_attempt
        else None
    )
    progressed = None if current is None else last_progress_at(stored_progress(current))
    return progressed_start_deadline(accepted, progressed, now)


def job_start_deadline(job: Job, accepted: datetime, now: datetime) -> datetime:
    """A start job's accepted deadline, extended by its orders' reported progress."""

    session = object_session(job)
    if session is None:
        return aware(accepted)
    attempts = session.scalars(
        select(AgentOperationAttempt)
        .join(
            StoredOperation,
            (AgentOperationAttempt.operation_id == StoredOperation.id)
            & (AgentOperationAttempt.attempt == StoredOperation.current_attempt),
        )
        .where(
            StoredOperation.parent_job_id == job.id,
            StoredOperation.kind == AgentOperation.RECIPE_START.value,
        )
    )
    progressed = [
        moment
        for attempt in attempts
        if (moment := last_progress_at(stored_progress(attempt))) is not None
    ]
    return progressed_start_deadline(accepted, max(progressed, default=None), now)


def lapsed_renewal_allowed(
    operation: StoredOperation,
    attempt: AgentOperationAttempt | None,
    now: datetime,
) -> bool:
    """Return whether a lapsed lease may still be re-acquired by its own fence.

    A lease lapse parks a healthy start when the Controller was briefly
    unreachable, and the operation's own start budget is the clock that says how
    long that start is still legitimate.  Until it is spent (or, once its load
    progresses, until it stalls), the executor that holds the fence may prove it
    is alive again; after it, nothing may.
    """

    deadline = start_deadline(operation, attempt, now)
    return deadline is not None and aware(now) < deadline


def attempt_holds_open_launch_budget(
    operation: StoredOperation,
    attempt: AgentOperationAttempt | None,
    now: datetime,
) -> bool:
    """Return whether this exact attempt still owns an open launch budget.

    Dependency: the attempt is the executor of a start that declared an
    immutable readiness budget.  Owner: the operation's current attempt, still
    running.  Deadline: that budget's instant, which derives from the plan's own
    readiness window and never from the lease being recovered, extended a stall
    window past the attempt's last reported progress.  Resume condition: the
    exact fence submits its outcome, or the budget elapses without progress.

    A start may legitimately be silent for the whole budget while its engine
    loads -- the recipe itself declares that window -- so the budget, not the
    lease the agent happened to accept, decides whether the attempt is still
    current.  The ownership facts are named here so every caller agrees on what
    "still current" means: only the operation's own attempt may use the
    allowance, so a newer attempt's takeover is never masked.
    """

    return (
        attempt is not None
        and attempt.attempt == operation.current_attempt
        and attempt.state == LifecycleState.RUNNING
        and lapsed_renewal_allowed(operation, attempt, now)
    )


def attempt_is_live(
    operation: StoredOperation,
    attempt: AgentOperationAttempt | None,
    now: datetime,
) -> bool:
    """Return whether an attempt still holds the operation's fence.

    This is the boundary that decides whether another owner may take the
    operation over, and which attempts count as expired, so a missing attempt, an
    attempt that already stopped, or a lease deadline at or before ``now`` is not
    live.  A still-current attempt inside its own launch budget is live as well,
    because the budget is the plan's declared readiness window and the lease
    exists to bound takeover latency, not to end a launch the plan permitted.
    It is deliberately not the renewal boundary: ``_active`` additionally lets
    this exact fence renew inside the operation's own start allowance, which
    restores a healthy attempt without ever letting a second owner in.
    """

    return (
        attempt is not None
        and attempt.state == LifecycleState.RUNNING
        and (
            aware(attempt.lease_deadline) > aware(now)
            or attempt_holds_open_launch_budget(operation, attempt, now)
        )
    )


def attempt_holds_order(
    operation: StoredOperation,
    attempt: AgentOperationAttempt | None,
    now: datetime,
    *,
    superseded: bool,
) -> bool:
    """Return whether an attempt still holds its order against takeover.

    A start's launch budget keeps the attempt of the current workload intent
    live while its engine loads.  A superseded order has no intent left to
    load for and no owner to make progress on it: only its lease -- the
    Spark's own claim -- holds it, so it ends once that lapses.
    """

    if not superseded:
        return attempt_is_live(operation, attempt, now)
    return (
        attempt is not None
        and attempt.state == agent_operation_states.RUNNING
        and aware(attempt.lease_deadline) > aware(now)
    )


def job_output_retention_expiry(receipt_observed_at: datetime) -> datetime:
    """The retained output bytes expire after 24 hours, across retries/offline.

    This bounds evidence custody, rather than timing out a running process.
    Anchor this once to the first undelivered exit receipt.
    """
    return aware(receipt_observed_at) + timedelta(hours=24)


def job_run_bound(session: Session, operation: StoredOperation) -> datetime | None:
    """The end of a job run's own deadline and stop grace, from its lease.

    The agent's ``job_past_its_bound`` counts from the later of the job's last
    progress and the lease deadline, plus the job's timeout and its stop
    timeout; a live job whose lease lapsed (restart, partition) is not in doubt
    before then, however long the generic recovery budget is.
    """

    if operation.kind != AgentOperation.RECIPE_JOB_RUN.value:
        return None
    payload = read_row_column(operation, "payload")
    attempt = session.scalar(
        select(AgentOperationAttempt).where(
            AgentOperationAttempt.operation_id == operation.id,
            AgentOperationAttempt.attempt == operation.current_attempt,
        )
    )
    if not isinstance(payload, RecipeJobRunRequest) or attempt is None:
        return None
    result = read_row_column(attempt, "result")
    if job_attempt_did_not_launch(result):
        # The attempt reported a wait before it dispatched the job: no job is
        # running, so no job deadline holds the order open. A wait every
        # attempt repeats then ends at the stored recovery deadline.
        return None
    plan = payload.compiled_execution_plan
    job = plan.job
    anchor = aware(attempt.lease_deadline)
    progressed = last_progress_at(stored_progress(attempt))
    if progressed is not None:
        anchor = max(anchor, aware(progressed))
    return anchor + timedelta(
        seconds=(0 if job is None else job.timeout_seconds)
        + plan.lifecycle.stop_timeout_seconds
    )


#: The stages a job run reports only before it dispatches its process:
#: delivering its artifacts and image, preparing its installation and model,
#: and laying out its storage, inputs and launch. A failure reported there
#: proves this attempt never launched the job. ``job-state``,
#: ``output-storage``, the runtime adapter and the stop stages also occur after
#: dispatch and are never in this set.
JOB_PRE_LAUNCH_STAGES = frozenset(
    {
        FailureStage.ARTIFACT_DISTRIBUTION,
        FailureStage.IMAGE_VERIFICATION,
        FailureStage.INSTALLATION_DIRECTORY,
        FailureStage.INSTALLATION_METADATA,
        FailureStage.INSTALLATION_PATH,
        FailureStage.JOB_INPUTS,
        FailureStage.LIFECYCLE_METADATA,
        FailureStage.MODEL_MATERIALIZATION,
        FailureStage.RUN_STORAGE,
        FailureStage.RUNTIME_CACHE,
        FailureStage.RUNTIME_METADATA,
        FailureStage.RUNTIME_PROJECTION,
    }
)


def _report_stage(result: object) -> FailureStage | None:
    if isinstance(result, AgentFailureResult):
        return result.stage
    if isinstance(result, RecipeJobRunResult) or not isinstance(result, Mapping):
        return None
    raw = result.get("stage")
    if isinstance(raw, FailureStage):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        return FailureStage(raw)
    except ValueError:
        return None


def job_attempt_did_not_launch(result: object) -> bool:
    """A job run's failure report proves this attempt never ran the job: it
    stopped at a pre-launch stage and carries no process receipt.  The report
    is a typed result or its stored document."""
    return _report_stage(result) in JOB_PRE_LAUNCH_STAGES


#: Orders a Spark's workload intent fences. A JobRun is never one: it belongs
#: to its run and is fenced by that run (RUNNING, its RunNode RUNNING, its
#: generation), so a load or Stop of another run on the Spark never cancels it.
#: The run's own Stop cancels exactly its jobs
#: (``request_run_job_cancellation_in_session``).
_WORKLOAD_INTENT_OPERATIONS = frozenset(
    {
        AgentOperation.RECIPE_INSTALL.value,
        AgentOperation.ARTIFACT_DISTRIBUTION.value,
        AgentOperation.RECIPE_START.value,
        AgentOperation.RECIPE_STOP.value,
        AgentOperation.RECIPE_UNINSTALL.value,
        AgentOperation.RECIPE_RECONCILE.value,
    }
)


def fencing_intent(operation: StoredOperation) -> int | None:
    """The Spark workload intent that fences ``operation``, if any.

    Decided by its kind, never by the ordinal column alone: an order of any
    other kind is never superseded by an intent, whatever ordinal it carries
    (a JobRun an older Controller stamped with one keeps running).
    """

    if operation.kind not in _WORKLOAD_INTENT_OPERATIONS:
        return None
    return operation.workload_intent_ordinal

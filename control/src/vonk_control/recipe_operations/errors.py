"""Errors for digest-bound recipe operations."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from vonk_agent_protocol.agent_words import Disposition
from vonk_agent_protocol.lifecycle_vocabulary import InvalidRequestReason, WaitReason
from vonk_agent_protocol.outcome import InvalidRequestError, UnknownOutcomeError
from vonk_control.failures.classification import disposition, error_detail, is_definite

if TYPE_CHECKING:
    from vonk_control.recipe_operations.interfaces import RecipeOperationView


class RecipeOperationConflict(RuntimeError):
    """A lifecycle request is stale, conflicting, or unsafe to execute."""


class RecipeRequestInvalid(InvalidRequestError, RecipeOperationConflict):
    """The request names an entity, argument or operation that cannot be acted on.

    It is refused at submit time, before anything is persisted, and the caller
    can change the request.  It is never raised for damaged stored state: that is
    rebuilt from evidence or retired as unknown (``lifecycle.evidence``).
    """


class RecipeRetryLater(UnknownOutcomeError, RecipeOperationConflict):
    """Unsettled facts observed by the request's bounded owner retry."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    def __init__(
        self, message: str, *, reason: WaitReason = WaitReason.OBSERVATION_UNAVAILABLE
    ) -> None:
        super().__init__(message, reason=reason)


class RecipeAdmissionDefect(InvalidRequestError, RecipeOperationConflict):
    """Admission raised a deterministic error: every attempt raises it again.

    A malformed stored document, a type or a value error never heals by
    waiting, so the operation ends with the cause as its evidence.
    """


class RecipeAdmissionPending(RecipeRetryLater):
    """Admission retains whether its cause waits or needs observation."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    def __init__(self, step: str, cause: BaseException) -> None:
        self.disposition = disposition(cause)
        super().__init__(f"{step} is waiting for {error_detail(cause)}")


def retry_later_unless_deterministic(
    step: str, cause: BaseException
) -> RecipeAdmissionDefect | RecipeRetryLater:
    """Keep the cause's disposition and name the admission step."""

    if not is_definite(cause):
        return RecipeAdmissionPending(step, cause)
    return RecipeAdmissionDefect(
        f"{step} cannot complete: {error_detail(cause)}",
        reason=InvalidRequestReason.UNSUPPORTED,
    )


class RecipeBuildOwnershipBusy(RecipeRetryLater):
    """A build's owner rows are locked by another writer: the cancellation that
    met it repeats its transaction, and the requester hears of it only after the
    attempts are spent."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    #: A live owner or dependency holds the work: a wait, never a spent retry.
    disposition = Disposition.WAIT


class RecipeOperationContended(RecipeRetryLater):
    """A recipe operation's owner row is held by another writer: retry later."""

    code = WaitReason.SCOPE_CHANGED.value

    #: A live owner holds the row: a wait, never a spent retry.
    disposition = Disposition.WAIT

    def __init__(
        self, message: str, *, reason: WaitReason = WaitReason.SCOPE_CHANGED
    ) -> None:
        super().__init__(message, reason=reason)


class _RouteNotWithdrawn(UnknownOutcomeError):
    """The run's route is listed again; withdraw it again before dispatching."""

    code = WaitReason.SCOPE_CHANGED.value


class _ServiceStopReplay(UnknownOutcomeError):
    """A competing continuation already committed the request's exact receipt.

    Unwind the withdrawal transaction before returning the observed operation;
    this reconciled outcome never enters the admission retry loop.
    """

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    def __init__(self, operation: RecipeOperationView) -> None:
        self.operation = operation
        super().__init__()


class RecipeReconciliationBlocked(UnknownOutcomeError, RecipeOperationConflict):
    """A corrupt installation lacks exact, current cleanup authority."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class RecipeArtifactJobCancellationPending(RecipeOperationConflict):
    """An issued one-shot job still needs its exact cancellation receipt."""

    def __init__(
        self, *, job_id: str, observe_due_at: datetime, observation_deadline: datetime
    ) -> None:
        super().__init__(f"artifact job cancellation is pending: {job_id}")
        self.job_id = job_id
        self.observe_due_at = observe_due_at
        self.observation_deadline = observation_deadline


class RecipeInstallPreflightExpired(RecipeOperationConflict):
    """Acceptance refused an identical plan on runtime preflight evidence.

    The receipt aged out, the host fingerprint moved, or it does not cover this
    recipe's requirements.  Nothing was persisted, so a caller that owns a
    bounded runtime preflight gate may rerun its ordinary probe and re-present
    the same plan; every other caller keeps treating this as the conflict it is.
    """

"""Idempotent submission and unknown-outcome reconciliation."""

from __future__ import annotations

import argparse
import math
import sys
import time
from collections.abc import Callable, Mapping
from typing import Any

from cluster_profiles.cli_outcome import (
    ObservationStatus,
    Submission,
    SubmissionAcceptance,
    SubmissionAction,
    SubmissionStage,
)
from cluster_profiles.cli_states_generated import PROFILE_REFUSAL_CODES
from cluster_profiles.control_client.errors import (
    ControlClientError,
    ControlConflict,
    ControlHTTPError,
    ControlMalformedResponse,
    ControlNotFound,
    ControlObservationUnavailable,
    ControlResponseTooLarge,
    ControlTransportError,
)
from cluster_profiles.controller_cli.common import (
    ControllerClient,
    _known_http_refusal_status,
)
from cluster_profiles.controller_cli.observation import _poll_path
from cluster_profiles.error_reporting import (
    ErrorContext,
    protocol_context,
    transport_context,
)


def _accepted_submission(args: argparse.Namespace, operation_id: str) -> None:
    args.submission.acceptance = SubmissionAcceptance.ACCEPTED
    args.submission.operation_id = operation_id


def _submit_idempotent_request(
    client: ControllerClient,
    args: argparse.Namespace,
    *,
    key: str,
    path: str,
    lookup: str,
    body: dict[str, object],
    noun: str,
    action: str,
    validate: Callable[[Mapping[str, object]], str],
    lookup_validate: Callable[[Mapping[str, object]], str] | None = None,
    reconnect: str,
    lookup_fetch: Callable[[float], object] | None = None,
    deadline: float | None = None,
    extra_headers: Mapping[str, str] | None = None,
    conflict_is_refusal: bool = False,
    parse: Callable[[Mapping[str, Any]], object] | None = None,
    lookup_parse: Callable[[Mapping[str, Any]], object] | None = None,
) -> dict[str, object]:
    """Bounded submission, exact-request reconciliation, and one identical replay.

    ``parse`` is the receipt's generated model, and the lookup's too unless
    ``lookup_parse`` names another.
    """
    normal_timeout = client.request_timeout_seconds
    if not math.isfinite(normal_timeout) or normal_timeout <= 0:
        raise ValueError("request timeout must be finite and positive")
    submission = Submission(
        key, path, lookup, 3 * normal_timeout, action=SubmissionAction(action)
    )
    args.submission = submission
    deadline = (
        time.monotonic() + submission.timeout_seconds if deadline is None else deadline
    )

    def end_unknown(*, interrupted: bool = False) -> None:
        _poll_path(
            client,
            lookup,
            {},
            args,
            deadline=time.monotonic(),
            fetch_initial=True,
            parse=lookup_parse or parse,
        )
        args.observation.reconnect_command = reconnect
        if interrupted:
            args.observation.status = ObservationStatus.INTERRUPTED

    if not (args.global_json or getattr(args, "json", False)):
        try:
            print(
                f"Request key: {key}\nReconnect: {reconnect}",
                file=sys.stderr,
                flush=True,
            )
        except BrokenPipeError:
            end_unknown(interrupted=True)
            return {}

    def request(
        method: str,
        target: str,
        stage: SubmissionStage,
        *,
        receipt_validator: Callable[[Mapping[str, object]], str] | None = None,
    ) -> dict[str, object]:
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControlTransportError(
                    f"{action} submission deadline reached",
                    context=ErrorContext(
                        operation=f"{noun}.{action}.{stage}",
                        endpoint=target,
                        code="control.submission_timeout",
                        source="transport",
                        transport="timeout",
                        decision="exit",
                    ),
                )
            result = (
                lookup_fetch(min(normal_timeout, remaining))
                if method == "GET" and lookup_fetch is not None
                else client.request(
                    method,
                    target,
                    body if method == "POST" else None,
                    timeout_seconds=min(normal_timeout, remaining),
                    retry=False,
                    **(
                        {"extra_headers": extra_headers}
                        if extra_headers is not None and method == "POST"
                        else {}
                    ),
                    parse=(lookup_parse or parse) if method == "GET" else parse,
                )
            )
            if not isinstance(result, dict):
                raise ControlMalformedResponse("submission receipt is unreadable")
            operation_id = (receipt_validator or validate)(result)
        except (ControlClientError, OSError) as error:
            context = error.context if isinstance(error, ControlClientError) else None
            if context is None:
                context = (
                    transport_context(
                        operation=f"{noun}.{action}.{stage}",
                        endpoint=target,
                        error=error,
                    )
                    if isinstance(error, (ControlTransportError, OSError))
                    else protocol_context(
                        operation=f"{noun}.{action}.{stage}", endpoint=target
                    )
                )
            # The Controller's own answer is evidence; keep its detail.
            detail = error.detail if isinstance(error, ControlHTTPError) else None
            submission.failures.append(
                {
                    "stage": stage,
                    **context.as_dict(),
                    **({"detail": detail} if detail is not None else {}),
                }
            )
            raise
        _accepted_submission(args, operation_id)
        return result

    retry_error: ControlHTTPError | ControlTransportError | None = None
    submit_error: ControlClientError | None = None
    retry_not_before = 0.0
    submission.acceptance = SubmissionAcceptance.UNKNOWN
    try:
        return request("POST", path, SubmissionStage.SUBMIT)
    except OSError:
        may_replay = True
    except ControlClientError as error:
        submit_error = error
        status = _known_http_refusal_status(error)
        if status in {400, 401, 403, 422} or (
            status == 409 and getattr(error, "code", None) in PROFILE_REFUSAL_CODES
        ):
            submission.acceptance = SubmissionAcceptance.REFUSED
            raise
        if status is not None or isinstance(
            error,
            (
                ControlMalformedResponse,
                ControlResponseTooLarge,
                ControlObservationUnavailable,
            ),
        ):
            # Diagnose by read only. An invalid receipt never licenses a replay.
            may_replay = False
        elif isinstance(error, ControlTransportError) or (
            isinstance(error, ControlHTTPError) and 500 <= error.status_code <= 599
        ):
            may_replay = True
            if error.retry_after_seconds is not None:
                retry_error = error
                now = time.monotonic()
                # A delay beyond this invocation's budget needs no timer and
                # must not overflow when represented as floating-point time.
                retry_not_before = (
                    deadline
                    if error.retry_after_seconds >= deadline - now
                    else now + error.retry_after_seconds
                )
        else:
            # A decoder may raise the base peer error; it is still an unknown,
            # not a second admission decision.
            may_replay = False

    def reconcile(_remaining: float) -> object:
        return request(
            "GET", lookup, SubmissionStage.LOOKUP, receipt_validator=lookup_validate
        )

    if lookup == path:
        # This endpoint owns idempotency; one exact same-key replay also
        # reconciles an unreadable receipt without authorizing another effect.
        may_replay = True
    else:
        try:
            return request(
                "GET", lookup, SubmissionStage.LOOKUP, receipt_validator=lookup_validate
            )
        except ControlNotFound:
            if may_replay:
                pass
            elif conflict_is_refusal and isinstance(submit_error, ControlConflict):
                # The Controller answered the submit with a conflict and holds no
                # request under this key: it was refused, not unknown. Its
                # answer reaches the caller, which may plan again.
                submission.acceptance = SubmissionAcceptance.REFUSED
                raise submit_error  # noqa: B904 -- re-raises an existing error; from would overwrite the __cause__ failure classification walks
            else:
                return _poll_path(
                    client,
                    lookup,
                    {},
                    args,
                    deadline=deadline,
                    fetch_initial=True,
                    fetch=reconcile,
                    attempts=3,
                    terminal=lambda _: True,
                )
        except (
            ControlClientError,
            OSError,
        ) as error:
            if isinstance(error, ControlClientError) and _known_http_refusal_status(
                error
            ) in {401, 403}:
                raise
            return _poll_path(
                client,
                lookup,
                {},
                args,
                deadline=deadline,
                fetch_initial=True,
                fetch=reconcile,
                attempts=3,
                terminal=lambda _: True,
            )
    if retry_error is not None:
        now = time.monotonic()
        delay = max(0.0, retry_not_before - now)
        if delay >= deadline - now:
            end_unknown()
            return {}
        if delay:
            time.sleep(delay)
    try:
        return request("POST", path, SubmissionStage.REPLAY)
    except (
        ControlClientError,
        OSError,
    ) as error:
        status = (
            _known_http_refusal_status(error)
            if isinstance(error, ControlClientError)
            else None
        )
        if status in {400, 401, 403, 422} or (
            status == 409 and getattr(error, "code", None) in PROFILE_REFUSAL_CODES
        ):
            raise
        if lookup == path:
            end_unknown()
            return {}
        return _poll_path(
            client,
            lookup,
            {},
            args,
            deadline=deadline,
            fetch_initial=True,
            fetch=reconcile,
            attempts=3,
            terminal=lambda _: True,
        )

"""The artifact job transport seam and its bounded recovery of unknown effects."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from cluster_profiles.control_client.errors import (
    ControlClientError,
    ControlHTTPError,
    ControlNotFound,
    ControlTransportError,
    TransferUnavailable,
)
from cluster_profiles.control_client.transfers import TransferReceipt
from cluster_profiles.controller_cli.common import _known_http_refusal_status


@runtime_checkable
class ArtifactJobClient(Protocol):
    @property
    def request_timeout_seconds(self) -> float: ...

    def request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, object] | None = None,
        *,
        extra_headers: Mapping[str, str] | None = None,
        query: Mapping[str, object] | None = None,
        timeout_seconds: float | None = None,
        parse: Callable[[Mapping[str, Any]], object] | None = None,
    ) -> dict[str, object]: ...

    def upload_file(
        self,
        path: str,
        source: Path,
        *,
        media_type: str,
        expected_sha256: str,
        expected_size: int,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]: ...

    def download_file(
        self,
        path: str,
        destination: Path,
        *,
        media_type: str,
        expected_sha256: str,
        expected_size: int,
        overwrite: bool,
        timeout_seconds: float | None = None,
    ) -> TransferReceipt: ...


_RECOVERY_ATTEMPTS = 3


def _transfer_client(client: ArtifactJobClient) -> ArtifactJobClient:
    if not callable(getattr(client, "upload_file", None)) or not callable(
        getattr(client, "download_file", None)
    ):
        raise TransferUnavailable
    return client


def _outcome_unknown(error: BaseException) -> bool:
    """Whether the request may have been carried out, or a repeat may go through.

    An intact 4xx answer is the Controller's verdict on the request, so a repeat
    gets the same one; 408 and 429 only say "not now"."""
    if isinstance(error, ControlClientError):
        return _known_http_refusal_status(error) in {None, 408, 429}
    return isinstance(error, OSError)


def _recover[T](
    client: ArtifactJobClient,
    send: Callable[[float], T],
    observe: Callable[[float], T | None],
) -> T:
    """Reconcile an unknown effect, then replay only identical authorized intent.

    A refused send is never repeated once an observation shows no effect: an
    earlier send, or a refusal this client could not read, may have had one.
    There is one total deadline and at most three sends and six observations.
    Unknown reads never become state-based admission decisions.
    """
    timeout = client.request_timeout_seconds
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("request timeout must be finite and positive")
    deadline = time.monotonic() + 3 * timeout
    last: BaseException = ControlTransportError("artifact request outcome is unknown")

    def remaining() -> float:
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise ControlTransportError(
                "artifact request observation deadline reached"
            ) from last
        return min(timeout, budget)

    for attempt in range(_RECOVERY_ATTEMPTS):
        refusal: BaseException | None = None
        try:
            return send(remaining())
        except (ControlClientError, OSError) as error:
            last = error
            if not _outcome_unknown(error):
                refusal = error
        for _ in range(2):
            try:
                observed = observe(remaining())
                if observed is not None:
                    return observed
                break
            except ControlNotFound:
                break
            except (ControlClientError, OSError) as error:
                if not _outcome_unknown(error):
                    if refusal is None:
                        raise
                    break
                last = error
        else:
            refusal = None  # nothing observed: the same request may go again
        if refusal is not None:
            raise refusal
        delay = min(0.1 * 2**attempt, max(0.0, deadline - time.monotonic()))
        retry_after = getattr(last, "retry_after_seconds", None)
        if retry_after is not None:
            budget = max(0.0, deadline - time.monotonic())
            delay = max(delay, budget if retry_after >= budget else float(retry_after))
        if attempt + 1 < _RECOVERY_ATTEMPTS and delay > 0:
            time.sleep(delay)
    if isinstance(last, ControlHTTPError):
        raise last
    raise ControlTransportError(
        "artifact request outcome remains unknown after bounded reconciliation"
    ) from last

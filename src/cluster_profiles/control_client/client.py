"""Bounded HTTPS requests, observation transfer and typed reads.

Every Controller call goes through ``request``: one bounded read over the HTTPS
transport, typed HTTP errors, bounded retries for re-readable answers. Typed
accessors parse inside that boundary, so a document their generated model
cannot read is a ``ControlSchemaRejected`` that can still name a contract
mismatch. Strict schema conformance is proven by the contract tests in CI.
"""

from __future__ import annotations

import binascii
import http.client
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from email.message import Message
from pathlib import Path
from typing import Any, Never, Self
from urllib.parse import quote

from cluster_profiles.cli_states import FAILED_JOB_STATES
from cluster_profiles.cli_states_generated import NEEDS_OPERATOR, SUCCEEDED
from cluster_profiles.control_client.common import (
    observation_delay,
    observation_unknown,
    typed,
)
from cluster_profiles.control_client.connection import (
    expiry_warning,
    resolve_credential,
    validated_origin,
)
from cluster_profiles.control_client.errors import (
    _STATUS_ERRORS,
    ControlClientError,
    ControlContractMismatch,
    ControlHTTPError,
    ControlMalformedResponse,
    ControlObservationUnavailable,
    ControlResponseTooLarge,
    ControlSchemaRejected,
    ControlTimeout,
    ControlTransportError,
    ControlTransportUnsupported,
    JobFailed,
    JobWaitingForOperator,
    _OpenedResponse,
    _retry_after_seconds,
    _structured_http_error_fields,
)
from cluster_profiles.control_client.transport import (
    _read_control_response,
    _read_token_file,
)
from cluster_profiles.control_transport import HTTPSSession, open_https
from cluster_profiles.error_reporting import (
    ClientCode,
    protocol_context,
    safe_request_id,
    transport_context,
)
from cluster_profiles.generated_control.limits import MAX_CONTROL_DOCUMENT_BYTES
from cluster_profiles.generated_control.models.fleet_profile_endpoints_view import (
    FleetProfileEndpointsView,
)
from cluster_profiles.generated_control.models.fleet_snapshot import FleetSnapshot
from cluster_profiles.generated_control.models.job_detail_response import (
    JobDetailResponse,
)
from cluster_profiles.generated_control.models.metric_spec import MetricSpec
from cluster_profiles.generated_control.observations import OBSERVATION_RESOURCES
from cluster_profiles.observation_transfer_reader import (
    ObservationTransferInvalid,
    ObservationTransferUnavailable,
    receive_observation,
)
from cluster_profiles.runtime_identity import stamped_runtime_identity

#: Default transport function, used to detect test monkeypatches on ``open_https``.
_DEFAULT_OPEN_HTTPS = open_https

#: Expiry warnings already printed by this process: one line per message.
_WARNED: set[str] = set()

#: Compatibility reads one client may make while none has answered.
_CONTRACT_READS = 3

_OBSERVATION_MEDIA_TYPE = "application/x-vonk-observation+ndjson"


def json_object(document: object) -> dict[str, object]:
    if not isinstance(document, dict):
        raise ControlMalformedResponse("control API response must be an object")
    return document


def _read_through(
    parse: Callable[[Mapping[str, Any]], object],
) -> Callable[[object], dict[str, object]]:
    """The received object, once the answer's generated model has read it."""

    def read(document: object) -> dict[str, object]:
        answer = json_object(document)
        typed(parse, answer)
        return answer

    return read


def _metric_specs(document: object) -> list[MetricSpec]:
    if not isinstance(document, list):
        raise ControlSchemaRejected("metric catalogue must be a list")
    return [typed(MetricSpec.from_dict, item) for item in document]


class ControlClient:
    def __init__(
        self,
        base_url: str,
        token_file: Path,
        *,
        opener: Callable[..., _OpenedResponse] | None = None,
        timeout_seconds: float = 15,
        artifact_transfer_timeout_seconds: float = 3_600,
    ) -> None:
        validated_origin(base_url)
        token = _read_token_file(token_file)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ControlClientError("request timeout must be finite and positive")
        if not 1 <= artifact_transfer_timeout_seconds <= 3_600:
            raise ControlClientError(
                "artifact transfer timeout must be between 1 and 3600 seconds"
            )
        self._base = base_url.rstrip("/")
        self._token = token
        self._session: HTTPSSession | None = None
        if opener is not None:
            self._opener: Callable[..., _OpenedResponse] = opener
        elif open_https is not _DEFAULT_OPEN_HTTPS:
            self._opener = open_https
        else:
            self._session = HTTPSSession()
            self._opener = self._session.open
        self._timeout = timeout_seconds
        self._artifact_transfer_timeout = artifact_transfer_timeout_seconds
        #: Whether the Controller serves another control contract: None until
        #: a schema rejection asks and the compatibility read answers.
        self._contract_differs: bool | None = None
        self._contract_reads = 0
        self._contract_reading = False

    def close(self) -> None:
        if self._session is not None:
            self._session.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, *_args: object) -> None:
        if self._session is not None:
            self._session.__exit__(exc_type, *_args)

    @property
    def request_timeout_seconds(self) -> float:
        """The per-request budget used to bound multi-call CLI submissions."""

        return self._timeout

    def _raise_contract_mismatch(self, error: ControlClientError) -> None:
        """Name a schema rejection from a Controller on another control contract.

        Only a well-formed success answer that its typed model rejects asks;
        transfer, framing, media type and JSON faults stay re-readable, and a
        received refusal (4xx/5xx) keeps its own disposition whatever its body.
        When the Controller's stable compatibility resource names a different
        control contract than the one this CLI was stamped with, re-reading
        cannot help: the answer is final and its typed recovery installs the
        accepted vonkctl. Unknown either side keeps the original error.
        """
        context = error.context
        status = context.http_status if context is not None else None
        if (
            not isinstance(error, ControlSchemaRejected)
            or context is None
            or (status is not None and not 200 <= status < 300)
            or not self._controller_contract_differs()
        ):
            return
        raise ControlContractMismatch(
            f"{error}; this vonkctl and the Controller run different control contracts",
            context=replace(context, code=ClientCode.CONTRACT_MISMATCH),
        ) from None

    def contract_mismatch_or(self, error: ControlClientError) -> ControlClientError:
        """The contract mismatch ``error`` stands for, else ``error`` itself."""
        if error.context is None:
            error.context = protocol_context(operation="control.read")
        try:
            self._raise_contract_mismatch(error)
        except ControlContractMismatch as mismatch:
            return mismatch
        return error

    def _controller_contract_differs(self) -> bool:
        """Read the Controller's contract identity; keep only an answer.

        A failed read is asked again on a later rejection, at most
        ``_CONTRACT_READS`` times per client; a read in flight never re-enters.
        """
        if self._contract_differs is not None:
            return self._contract_differs
        shipped = stamped_runtime_identity().control_contract_sha256
        if (
            shipped is None
            or self._contract_reading
            or self._contract_reads >= _CONTRACT_READS
        ):
            return False
        self._contract_reading = True
        self._contract_reads += 1
        try:
            compatibility = self.request(
                "GET", "/api/cli/contract", timeout_seconds=5, retry=False
            )
        except ControlClientError:
            return False
        finally:
            self._contract_reading = False
        api = compatibility.get("api")
        served = api.get("control_contract_sha256") if isinstance(api, dict) else None
        if isinstance(served, str):
            self._contract_differs = served != shipped
        return self._contract_differs is True

    def _request_timeout(self, requested: float | None) -> float:
        if requested is not None and (not math.isfinite(requested) or requested <= 0):
            raise ControlClientError("request timeout must be finite and positive")
        return self._timeout if requested is None else min(self._timeout, requested)

    @classmethod
    def from_environment(
        cls, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> Self:
        credential = resolve_credential()
        warning = expiry_warning(credential, now())
        if warning and warning not in _WARNED:
            _WARNED.add(warning)
            print(warning, file=sys.stderr)
        return cls(credential.url, credential.token_file)

    def request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, object] | None = None,
        *,
        extra_headers: Mapping[str, str] | None = None,
        query: Mapping[str, object] | None = None,
        timeout_seconds: float | None = None,
        retry: bool = True,
        parse: Callable[[Mapping[str, Any]], object] | None = None,
    ) -> dict[str, object]:
        """One Controller JSON object (``{}`` for an empty success).

        ``parse`` is the answer's generated model (``Model.from_dict``): the
        answer is read through it inside the exchange, so a refusal is re-read
        and can name a contract mismatch, and the received document is returned.
        """
        return self._exchange(
            method,
            path,
            payload,
            parse=json_object if parse is None else _read_through(parse),
            extra_headers=extra_headers,
            query=query,
            timeout_seconds=timeout_seconds,
            retry=retry,
        )

    def _exchange[Result](
        self,
        method: str,
        path: str,
        payload: Mapping[str, object] | None = None,
        *,
        parse: Callable[[object], Result],
        extra_headers: Mapping[str, str] | None = None,
        query: Mapping[str, object] | None = None,
        timeout_seconds: float | None = None,
        retry: bool = True,
    ) -> Result:
        """Send once, re-read a re-readable answer within budget, then parse it.

        Only a GET is sent again, and only after a re-readable failure;
        ``parse`` runs inside the attempt, so its typed rejection keeps HTTP
        evidence.
        """
        timeout = self._request_timeout(timeout_seconds)
        if not path.startswith("/api/") or ".." in path:
            raise ControlClientError("control API path is invalid")
        route_path = path
        if query:
            path = f"{path}?{urllib.parse.urlencode(query, doseq=True)}"
        data = None
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        if extra_headers is not None:
            headers.update(extra_headers)
        if payload is not None:
            data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self._base + path, data=data, headers=headers, method=method
        )
        operation = f"{method} {route_path}"[:160]
        resource = OBSERVATION_RESOURCES.get(route_path) if method == "GET" else None
        deadline = time.monotonic() + timeout
        attempt = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControlTransportError("control observation deadline elapsed")
            status = None
            response_headers = Message()
            try:
                if resource is not None:
                    status, document = self._read_observation(
                        request, remaining, route_path, resource
                    )
                else:
                    status, content, response_headers = _read_control_response(
                        self._opener, request, remaining
                    )
                    document = self._response_document(
                        method, route_path, status, content, response_headers
                    )
                result = parse(document)
                if time.monotonic() >= deadline:
                    raise ControlTransportError("control observation deadline elapsed")
                return result
            except ControlClientError as error:
                if (
                    isinstance(error, ControlMalformedResponse)
                    and error.context is None
                ):
                    error.context = replace(
                        protocol_context(operation=operation, endpoint=route_path),
                        http_status=status,
                        request_id=safe_request_id(
                            response_headers.get("x-request-id")
                        ),
                    )
                    error.retry_after_seconds = _retry_after_seconds(
                        response_headers.get("retry-after")
                    )
                self._raise_contract_mismatch(error)
                if not retry or method != "GET" or not observation_unknown(error):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(observation_delay(error, attempt, remaining))
                attempt += 1
                if time.monotonic() >= deadline:
                    raise

    def _read_observation(
        self, request: urllib.request.Request, timeout: float, path: str, resource: str
    ) -> tuple[int, object]:
        """Return one whole observation only after its verified final receipt.

        The framed transfer bounds every record and checks order, byte count and
        SHA-256 before any domain fact is returned; bytes are spooled, so there is
        no invented aggregate size cap.
        """
        deadline = time.monotonic() + timeout
        request.add_header("Accept", _OBSERVATION_MEDIA_TYPE)
        status: int | None = None
        request_id: str | None = None
        received_retry_after: int | None = None
        context = protocol_context(operation=f"GET {path}", endpoint=path)
        try:
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("observation attempt deadline elapsed")
                response = self._opener(request, timeout=remaining)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                status = (
                    response.code
                    if isinstance(response, urllib.error.HTTPError)
                    else response.status
                )
                request_id = safe_request_id(response.headers.get("x-request-id"))
                received_retry_after = _retry_after_seconds(
                    response.headers.get("retry-after")
                )
                context = replace(context, http_status=status, request_id=request_id)
                if status in (401, 403):
                    raise _STATUS_ERRORS[status](
                        status,
                        "control API authorization denied",
                        received_retry_after,
                        code=response.headers.get("x-vonk-error-code"),
                        operation=f"GET {path}",
                        endpoint=path,
                        request_id=request_id,
                    )
                if not 200 <= status < 300:
                    self._raise_http_error(
                        "GET",
                        path,
                        status,
                        response.read(MAX_CONTROL_DOCUMENT_BYTES + 1),
                        response.headers,
                    )
                actual_media = (
                    response.headers.get("content-type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                )
                if actual_media != _OBSERVATION_MEDIA_TYPE:
                    raise ValueError("observation transfer content type differs")
                return status, receive_observation(
                    response,
                    resource=resource,
                    record_max_bytes=MAX_CONTROL_DOCUMENT_BYTES,
                    deadline=deadline,
                    validate_payload=lambda document: document,
                )
        except ObservationTransferUnavailable as error:
            raise ControlObservationUnavailable(
                error.reason_code, error.detail, context=context
            ) from None
        except ObservationTransferInvalid as error:
            raise ControlMalformedResponse(
                f"Complete observation unavailable: {error}",
                retry_after_seconds=received_retry_after,
                context=context,
            ) from None
        except (
            ControlHTTPError,
            ControlObservationUnavailable,
            ControlTransportUnsupported,
        ):
            raise
        except (ControlMalformedResponse, ControlResponseTooLarge) as error:
            # The bounded HTTP error parser already classified this failure.
            # Preserve that cause and attach only the status/correlation
            # evidence received before the body was read.
            error.retry_after_seconds = received_retry_after
            if error.context is None:
                error.context = context
            raise
        except (OSError, urllib.error.URLError, http.client.HTTPException) as error:
            failure = replace(
                transport_context(operation=f"GET {path}", endpoint=path, error=error),
                http_status=status,
                request_id=request_id,
            )
            raise ControlTransportError(
                failure.render("observation transfer failed"),
                context=failure,
                retry_after_seconds=received_retry_after,
            ) from None
        except (
            ValueError,
            TypeError,
            RecursionError,
            binascii.Error,
            ControlClientError,
        ):
            raise ControlMalformedResponse(
                "Complete observation unavailable: the transfer is unreadable",
                retry_after_seconds=received_retry_after,
                context=context,
            ) from None

    def _raise_http_error(
        self,
        method: str,
        route_path: str,
        status: int,
        content: bytes,
        response_headers: Message,
    ) -> Never:
        """Parse the bounded non-success body and always raise its owning error."""

        if len(content) > MAX_CONTROL_DOCUMENT_BYTES:
            raise ControlResponseTooLarge("control API response exceeds safety limit")
        try:
            problem = json.loads(content)
        except RecursionError, UnicodeDecodeError, json.JSONDecodeError:
            problem = None
        detail = problem.get("detail") if isinstance(problem, dict) else None
        problem_context = (
            problem.get("context") if isinstance(problem, Mapping) else None
        )
        error_type = _STATUS_ERRORS.get(status, ControlHTTPError)
        fields, body_retry_after = _structured_http_error_fields(problem)
        if fields.get("code") is None:
            fields["code"] = response_headers.get("x-vonk-error-code")
        retry_after = _retry_after_seconds(response_headers.get("retry-after"))
        if retry_after is None and type(body_retry_after) is int:
            retry_after = body_retry_after
        raise error_type(
            status,
            detail if isinstance(detail, str) else "control API request failed",
            retry_after,
            **fields,
            sensitive_values=(self._token,),
            operation=f"{method} {route_path}"[:160],
            endpoint=route_path,
            request_id=response_headers.get("x-request-id")
            or (
                problem_context.get("request_id")
                if isinstance(problem_context, Mapping)
                else None
            ),
        )

    def _response_document(
        self,
        method: str,
        route_path: str,
        status: int,
        content: bytes,
        response_headers: Message,
    ) -> object:
        """Decode the bounded body while the caller retains HTTP evidence."""

        if not 200 <= status < 300:
            self._raise_http_error(
                method, route_path, status, content, response_headers
            )
        if len(content) > MAX_CONTROL_DOCUMENT_BYTES:
            raise ControlResponseTooLarge("control API response exceeds safety limit")
        if status == 204 or not content:
            return {}
        media_type = response_headers.get("content-type", "").split(";", 1)[0]
        if media_type.strip().lower() != "application/json":
            raise ControlMalformedResponse(
                "control API returned an invalid content type"
            )
        try:
            return json.loads(content)
        except RecursionError:
            raise ControlMalformedResponse(
                "control API response exceeds the nesting limit"
            ) from None
        except UnicodeDecodeError, json.JSONDecodeError:
            raise ControlMalformedResponse(
                "control API returned invalid JSON"
            ) from None

    def get(self, path: str) -> dict[str, object]:
        return self.request("GET", path)

    def fleet(self) -> FleetSnapshot:
        return self._exchange(
            "GET",
            "/api/fleet",
            parse=lambda document: typed(FleetSnapshot.from_dict, document),
        )

    def metrics_catalogue(self) -> list[MetricSpec]:
        """The metric descriptions (a JSON list, so not a ``request`` document)."""

        return self._exchange("GET", "/api/metrics/catalogue", parse=_metric_specs)

    def job(
        self, job_id: str, *, timeout_seconds: float | None = None
    ) -> JobDetailResponse:
        return self._exchange(
            "GET",
            f"/api/jobs/{quote(job_id, safe='')}",
            timeout_seconds=timeout_seconds,
            parse=lambda document: typed(JobDetailResponse.from_dict, document),
        )

    def wait_job(
        self, job_id: str, timeout: float, interval: float
    ) -> JobDetailResponse:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ControlClientError("wait timeout must be finite and positive")
        if not math.isfinite(interval) or interval <= 0:
            raise ControlClientError("wait interval must be finite and positive")
        deadline = time.monotonic() + timeout
        result: JobDetailResponse | None = None
        failures = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControlTimeout(job_id, result, sensitive_values=(self._token,))
            try:
                candidate = self.job(job_id, timeout_seconds=remaining)
                if candidate.id != job_id:
                    raise ControlMalformedResponse(
                        "job observation identifies another job"
                    )
                if time.monotonic() >= deadline:
                    raise ControlTimeout(
                        job_id, result, sensitive_values=(self._token,)
                    )
                result = candidate
            except ControlClientError as error:
                if not observation_unknown(error):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ControlTimeout(
                        job_id, result, sensitive_values=(self._token,)
                    ) from error
                time.sleep(observation_delay(error, failures, remaining))
                failures += 1
                continue
            failures = 0
            if result.state == SUCCEEDED:
                return result
            if result.state in FAILED_JOB_STATES:
                raise JobFailed(result, sensitive_values=(self._token,))
            if result.state == NEEDS_OPERATOR:
                raise JobWaitingForOperator(result, sensitive_values=(self._token,))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControlTimeout(job_id, result, sensitive_values=(self._token,))
            if interval >= remaining:
                time.sleep(remaining)
                raise ControlTimeout(job_id, result, sensitive_values=(self._token,))
            time.sleep(interval)

    def profile_endpoints(
        self, number: int, alias: str | None = None
    ) -> FleetProfileEndpointsView:
        return self._exchange(
            "GET",
            f"/api/profile/{number}/endpoints",
            query={"alias": alias} if alias is not None else None,
            parse=lambda document: typed(FleetProfileEndpointsView.from_dict, document),
        )

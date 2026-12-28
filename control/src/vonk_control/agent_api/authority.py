"""Agent api: authority concerns."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from contextlib import suppress
from typing import Annotated, Any, cast

from fastapi import APIRouter, HTTPException, Path, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from vonk_agent_protocol.agent_operations import AgentOperation as OperationKind
from vonk_agent_protocol.contracts import AgentDirective, AgentProgress, AgentResult
from vonk_agent_protocol.enrollment import (
    ActivateRequest,
    EnrollmentObservationReply,
    ExpiredRenewRequest,
    IssuedCertificateResponse,
    RenewRequest,
)
from vonk_agent_protocol.grant_requests import (
    AgentUpgradeGrantRequest,
    HostHelperGrantResponse,
    HostRuntimeGrantRequest,
    OrphanStopGrantRequest,
    PackageActivationGrantRequest,
)
from vonk_agent_protocol.host_helper import (
    ContainerRuntimeAction,
    SignedHostHelperGrant,
)
from vonk_agent_protocol.lifecycle_vocabulary import SecurityRefusalReason, WaitReason
from vonk_agent_protocol.outcome import UnknownError, UnknownOutcomeError
from vonk_agent_protocol.reason_codes.admission import ControllerErrorCode as Code
from vonk_control.agent_api.common import (
    AgentApiServices,
    EnrollmentRateLimiter,
    _authenticated_identity,
    _body_node_matches,
    _host_grant_response,
    _log_evidence_warnings,
    _require_enrollment,
    _require_services,
    _validated_authenticated_source,
    contract_verdict_or_wait,
    is_contract_verdict,
)
from vonk_control.agent_jobs.contracts import (
    CLAIM_LEASE_SECONDS,
    AgentResultRefused,
    StaleAgentAttempt,
)
from vonk_control.auth import AgentIdentity, validated_agent_identity_from_scope
from vonk_control.enrollment.body import _bounded_enrollment_body
from vonk_control.enrollment.responses import (
    _issued_response,
    _json_response,
    unknown_response,
)
from vonk_control.enrollment.types import (
    EnrollmentDenied,
    EnrollmentIssuanceUncertain,
    ExpiredRenewalGraceExhausted,
    RenewalIssuanceUncertain,
)
from vonk_control.evidence_repeats import note_repeat, note_success
from vonk_control.host_authority.helper import (
    HostHelperAuthorityError,
    HostRuntimeAuthorityService,
    HostRuntimeEvidenceUnavailable,
    HostRuntimeGrantUnsatisfiable,
    HostRuntimeLeaseLapsed,
    OrphanStopRunOwned,
)
from vonk_control.http_errors import SecurityHTTPError
from vonk_control.logging import redact_text
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation, AgentOperationAttempt
from vonk_control.operator_acceptance.receipt_contract import ReceiptPolicy
from vonk_control.operator_acceptance.resolution import (
    ControllerAPIRoute,
    operator_acceptance,
)
from vonk_control.repeated_evidence_contract import (
    RepeatedEvidenceSubject,
    host_grant_subject,
)
from vonk_control.route_declarations import raw_json_body


class _LeaseLapsedWait(UnknownOutcomeError):
    """The retry-later answer that names its wait in ``x-vonk-error-code``."""

    code = WaitReason.LEASE_LAPSED.value


class _GrantEvidenceUnavailable(UnknownOutcomeError):
    """The observation wait answered when the grant evidence cannot be read."""

    code = WaitReason.OBSERVATION_UNAVAILABLE.value


def issue_host_runtime_grant(
    service: HostRuntimeAuthorityService,
    body: HostRuntimeGrantRequest,
    *,
    node_id: str,
    certificate_serial: str,
) -> SignedHostHelperGrant:
    """Grant the agent's request exactly as sent, for its mTLS identity."""
    return service.issue_grant(
        node_id=node_id,
        fence=body.fence,
        action=ContainerRuntimeAction(body.action),
        request_sha256=body.request_sha256,
        start_plan_sha256=body.start_plan_sha256,
        stop_plan_sha256=body.stop_plan_sha256,
        run_generation=body.run_generation,
        runtime_run_id=body.runtime_run_id,
        runtime_target_id=body.runtime_target_id,
        runtime_installation_id=body.runtime_installation_id,
        installation_id=body.installation_id,
        reconciliation_identity=body.reconciliation_identity,
        installation_intent_nonce=body.installation_intent_nonce,
        certificate_serial=certificate_serial,
        expires_in_seconds=body.expires_in_seconds,
    )


#: The subject a Spark's refused results are counted under: one per Spark,
#: cleared by its next accepted result.
RESULT_REFUSALS = RepeatedEvidenceSubject.AGENT_RESULT


def _refusal_detail(error: RequestValidationError) -> str:
    first = next(iter(error.errors()), {})
    where = ".".join(str(part) for part in first.get("loc", ()))
    return redact_text(f"{where}: {first.get('msg', 'invalid')}")[:256]


def install_authority_routes(
    agent: APIRouter, services: AgentApiServices | None, limiter: EnrollmentRateLimiter
) -> None:
    # Every route here except /renew/expired is unreachable without
    # services: the auth middleware answers 401 first.
    required = cast(AgentApiServices, services)

    def note_result(request: Request, refused: str | None) -> None:
        # A result refused on every delivery is shown as repeated evidence,
        # never acted on; the Spark's next accepted result clears it.
        identity = validated_agent_identity_from_scope(dict(request.scope))
        if identity is None:
            return
        with suppress(SQLAlchemyError), required.sessions.begin() as session:
            if refused is None:
                note_success(session, RESULT_REFUSALS, identity.node_id)
            else:
                note_repeat(
                    session,
                    RESULT_REFUSALS,
                    identity.node_id,
                    Code.INVALID_REQUEST,
                    now=required.clock(),
                    detail=refused,
                )

    class NotedResultRoute(ControllerAPIRoute):
        """A result body refused before the route runs is still counted."""

        def get_route_handler(
            self,
        ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
            handler = super().get_route_handler()

            async def noted(request: Request) -> Response:
                try:
                    return await handler(request)
                except RequestValidationError as error:
                    await run_in_threadpool(
                        note_result, request, _refusal_detail(error)
                    )
                    raise

            return noted

    def note_grant(
        node_id: str, subject: str, *, denied: SecurityRefusalReason | None
    ) -> None:
        # A grant denied on every ask is shown as repeated evidence; the
        # answer itself is unchanged, and a granted ask clears it.
        with suppress(SQLAlchemyError), required.sessions.begin() as session:
            if denied is not None:
                note_repeat(
                    session,
                    subject,
                    node_id,
                    denied,
                    now=required.clock(),
                )
            else:
                note_success(session, subject, node_id)

    def observe_grant(
        issue: Callable[[], SignedHostHelperGrant],
        evidence_available: Callable[[], bool] = lambda: True,
        *,
        node_id: str,
        subject: str,
    ) -> SignedHostHelperGrant:
        # A new read of the exact authority precedes the first attempt and its
        # single re-read. No grant is issued on unreadable evidence, and this
        # request owns no durable slot; the agent's normal retry handles the rest.
        for _ in range(2):
            try:
                grant = issue()
            except HostRuntimeGrantUnsatisfiable as refused:
                # Deterministic: this attempt's plan can never be granted. A
                # definite answer the agent ends the work with, not a wait.
                raise HTTPException(
                    status_code=409,
                    detail="grant authority can never bind this attempt",
                    headers={"x-vonk-error-code": refused.reason.value},
                ) from None
            except HostRuntimeLeaseLapsed:
                # Not an evidence gap a re-read closes: the heartbeat renews the
                # lease. Answer at once; the agent's next execution asks again.
                raise _LeaseLapsedWait(
                    "grant authority awaits attempt lease renewal",
                    reason=WaitReason.LEASE_LAPSED,
                ) from None
            except HostRuntimeEvidenceUnavailable:
                # Evidence not readable yet: observe again, then retry later.
                continue
            except HostHelperAuthorityError as refused:
                try:
                    if not evidence_available():
                        continue
                except KeyError, TypeError, ValueError, SQLAlchemyError:
                    continue
                # The authority's denied binding remains a security refusal.
                note_grant(node_id, subject, denied=refused.denial_reason)
                denial = SecurityHTTPError(
                    status_code=403, detail="grant authority denied"
                )
                denial.headers = {"x-vonk-error-code": refused.denial_reason.value}
                raise denial from None
            except KeyError, TypeError, ValueError, SQLAlchemyError:
                continue
            note_grant(node_id, subject, denied=None)
            return grant
        raise _GrantEvidenceUnavailable(
            "grant authority observation is unavailable",
            reason=WaitReason.OBSERVATION_UNAVAILABLE,
        )

    def attempt_evidence(fence: str) -> bool:
        # Inspect only availability after the authority's answer. This is no
        # independent authorization test and cannot mint or broaden a grant.
        with required.sessions() as session:
            attempt = session.scalar(
                select(AgentOperationAttempt).where(
                    AgentOperationAttempt.fence == fence
                )
            )
            if attempt is None:
                return False
            operation = session.get(AgentOperation, attempt.operation_id)
            return (
                operation is not None
                and session.get(Job, operation.parent_job_id) is not None
            )

    def activation_evidence(node_id: str) -> bool:
        with required.sessions() as session:
            return (
                session.scalar(
                    select(AgentOperation.id)
                    .where(
                        AgentOperation.node_id == node_id,
                        AgentOperation.kind == OperationKind.AGENT_UPGRADE,
                    )
                    .limit(1)
                )
                is not None
            )

    def helper_identity(request: Request) -> AgentIdentity:
        return _authenticated_identity(request)

    def host_runtime_service() -> HostRuntimeAuthorityService:
        authority = required.host_runtime_authority
        if authority is None:
            raise HTTPException(
                status_code=503, detail="host runtime authority unavailable"
            )
        return authority

    @agent.post("/host-runtime/grant", response_model=HostHelperGrantResponse)
    @operator_acceptance(ReceiptPolicy.AGENT_GRANT)
    def host_runtime_grant(body: HostRuntimeGrantRequest, request: Request) -> Response:
        identity = helper_identity(request)
        authority = host_runtime_service()
        grant = observe_grant(
            lambda: issue_host_runtime_grant(
                authority,
                body,
                node_id=identity.node_id,
                certificate_serial=identity.certificate_serial,
            ),
            evidence_available=lambda: attempt_evidence(body.fence),
            node_id=identity.node_id,
            subject=host_grant_subject(body.action),
        )
        return _json_response(_host_grant_response(grant))

    @agent.post(
        "/recipe-runs/{run_id}/orphan-stop-grant",
        response_model=HostHelperGrantResponse,
        responses={
            409: {"description": "The run is owned: wanted here or in a live operation"}
        },
    )
    # A stateless capability: it reads no accepted attempt and stores nothing,
    # so there is no owner row for a receipt to name.
    @operator_acceptance(ReceiptPolicy.OBSERVATION)
    def orphan_stop_grant(
        run_id: Annotated[
            str, Path(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
        ],
        body: OrphanStopGrantRequest,
        request: Request,
    ) -> Response:
        """Grant the stop of a running container this Controller has no claim on.

        The Spark names the container by its managed labels. The grant is
        refused (409) while the run is wanted on this Spark or a live operation
        owns it; the agent asks again on a later cycle.
        """

        identity = helper_identity(request)
        authority = host_runtime_service()
        binding = body.binding()
        if binding.run_id != run_id:
            raise RequestValidationError(
                [
                    {
                        "type": "value_error",
                        "loc": ("path", "run_id"),
                        "msg": "the run differs from the one the stop names",
                        "input": run_id,
                    }
                ]
            )

        def issue() -> SignedHostHelperGrant:
            try:
                return authority.issue_orphan_stop_grant(
                    node_id=identity.node_id,
                    certificate_serial=identity.certificate_serial,
                    run_id=run_id,
                    fence=body.fence,
                    request_sha256=body.request_sha256,
                    stop_plan_sha256=binding.stop_plan_sha256,
                    run_generation=binding.run_generation,
                    runtime_target_id=binding.target_id,
                    runtime_installation_id=binding.installation_id,
                    expires_in_seconds=body.expires_in_seconds,
                )
            except OrphanStopRunOwned:
                raise HTTPException(
                    status_code=409, detail="recipe run is owned"
                ) from None

        grant = observe_grant(
            issue,
            node_id=identity.node_id,
            subject=host_grant_subject(ContainerRuntimeAction.STOP),
        )
        return _json_response(_host_grant_response(grant))

    @agent.post(
        "/agent-upgrade/activation-grant", response_model=HostHelperGrantResponse
    )
    @operator_acceptance(ReceiptPolicy.AGENT_GRANT)
    def package_activation_grant(
        body: PackageActivationGrantRequest, request: Request
    ) -> Response:
        identity = helper_identity(request)
        grant = observe_grant(
            lambda: host_runtime_service().issue_package_activation_grant(
                node_id=identity.node_id,
                receipt=body.receipt,
                runtime_identity=body.runtime_identity,
                certificate_serial=identity.certificate_serial,
            ),
            evidence_available=lambda: activation_evidence(identity.node_id),
            node_id=identity.node_id,
            subject=RepeatedEvidenceSubject.PACKAGE_ACTIVATION_GRANT,
        )
        return _json_response(_host_grant_response(grant))

    @agent.post("/agent-upgrade/grant", response_model=HostHelperGrantResponse)
    @operator_acceptance(ReceiptPolicy.AGENT_GRANT)
    def agent_upgrade_grant(
        body: AgentUpgradeGrantRequest, request: Request
    ) -> Response:
        identity = helper_identity(request)
        authority = host_runtime_service()
        grant = observe_grant(
            lambda: authority.issue_agent_upgrade_grant(
                node_id=identity.node_id,
                fence=body.fence,
                package_sha256=body.package_sha256,
                package_signature=body.package_signature,
                certificate_serial=identity.certificate_serial,
                expires_in_seconds=body.expires_in_seconds,
            ),
            evidence_available=lambda: attempt_evidence(body.fence),
            node_id=identity.node_id,
            subject=RepeatedEvidenceSubject.AGENT_UPGRADE_GRANT,
        )
        return _json_response(_host_grant_response(grant))

    @agent.post("/heartbeat", response_model=AgentDirective)
    @operator_acceptance(ReceiptPolicy.AGENT_HEARTBEAT)
    def heartbeat(body: AgentProgress, request: Request) -> Response:
        identity = _authenticated_identity(request)
        message = body
        _log_evidence_warnings(body, endpoint="heartbeat", node_id=identity.node_id)
        source = _validated_authenticated_source(request, required, identity)
        try:
            response = required.operations.heartbeat(
                message,
                message.progress,
                CLAIM_LEASE_SECONDS,
                source=source,
            )
        except StaleAgentAttempt as error:
            if required.operations.known_superseded_cancellation(
                message, source=source
            ):
                logging.getLogger("vonk_control.agent_api").info(
                    "ignored heartbeat for superseded cancelled fence %s",
                    message.fence,
                )
                raise HTTPException(
                    status_code=409,
                    detail="superseded operation was cancelled",
                    headers={
                        "x-vonk-error-code": Code.SUPERSEDED_OPERATION_CANCELLED.value
                    },
                ) from None
            required.operations.record_boundary_refusal(
                str(message.fence),
                boundary="heartbeat",
                check="stale-attempt",
            )
            raise HTTPException(status_code=409, detail=str(error)) from None
        except ValueError as error:
            required.operations.record_boundary_refusal(
                str(message.fence),
                boundary="heartbeat",
                check="invalid-progress",
            )
            raise HTTPException(status_code=409, detail=str(error)) from None
        return _json_response(AgentDirective.model_validate(response))

    @operator_acceptance(ReceiptPolicy.AGENT_RESULT)
    def result(body: AgentResult, request: Request) -> Response:
        identity = _authenticated_identity(request)
        message = body
        _log_evidence_warnings(body, endpoint="result", node_id=identity.node_id)
        source = _validated_authenticated_source(request, required, identity)
        try:
            # The failed-result identity rule (a failed status plus a stable
            # error code) is part of the operation result contract and is
            # applied by ``validate_result_for_operation`` inside
            # ``record_result``.  Keeping no second copy here is what makes the
            # producer and the ingress enforce exactly one rule.
            required.operations.record_result(message, source=source)
        except StaleAgentAttempt as error:
            try:
                required.operations.record_late_result(message, source=source)
            except StaleAgentAttempt:
                required.operations.record_boundary_refusal(
                    str(message.fence),
                    boundary="result",
                    check="stale-attempt",
                )
                raise HTTPException(status_code=409, detail=str(error)) from None
            except ValueError as invalid:
                if is_contract_verdict(invalid):
                    required.operations.record_boundary_refusal(
                        str(message.fence),
                        boundary="result",
                        check="late-result-invalid",
                    )
                contract_verdict_or_wait(invalid)
            return Response(status_code=status.HTTP_202_ACCEPTED)
        except ValueError as error:
            if is_contract_verdict(error):
                required.operations.record_boundary_refusal(
                    str(message.fence),
                    boundary="result",
                    check="invalid-result",
                )
            if isinstance(error, AgentResultRefused):
                # The contract refuses these bytes on every delivery: settle the
                # authenticated attempt failed (invalid contract) with the
                # validation detail, instead of letting its lease lapse into a
                # reissue of the same work.
                with suppress(StaleAgentAttempt, UnknownOutcomeError):
                    required.operations.fail(
                        str(message.fence),
                        f"agent result refused at input validation: {error}",
                        source=source,
                    )
            contract_verdict_or_wait(error)
        note_result(request, None)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    agent.add_api_route(
        "/result",
        result,
        methods=["POST"],
        status_code=status.HTTP_204_NO_CONTENT,
        route_class_override=NotedResultRoute,
    )

    @agent.post(
        "/renew/expired",
        response_model=IssuedCertificateResponse,
        responses={503: {"model": EnrollmentObservationReply}},
    )
    @raw_json_body(ExpiredRenewRequest)
    @operator_acceptance(ReceiptPolicy.ENROLLMENT_ISSUE)
    async def renew_expired(request: Request) -> Response:
        required = _require_services(services)
        if not limiter.admit():
            raise HTTPException(
                status_code=429,
                detail="expired renewal rate limit exceeded",
                headers={"retry-after": str(limiter.retry_after_seconds())},
            )
        raw = await _bounded_enrollment_body(request)
        try:
            body = ExpiredRenewRequest.model_validate_json(raw)
        except ValidationError:
            raise HTTPException(
                status_code=422, detail="expired renewal proof is malformed"
            ) from None
        try:
            issued = await asyncio.to_thread(
                _require_enrollment(required).renew_expired, body
            )
        except (EnrollmentIssuanceUncertain, RenewalIssuanceUncertain) as error:
            return unknown_response(error)
        except EnrollmentDenied as error:
            code = (
                error.reason_code
                if isinstance(error, ExpiredRenewalGraceExhausted)
                else SecurityRefusalReason.AGENT_EXPIRED_RENEWAL_REFUSED
            )
            response = _json_response(
                {"detail": {"reason_code": code, "message": str(error)}},
                status_code=403,
            )
            response.headers["X-Vonk-Error-Code"] = code
            return response
        except ValueError as error:
            contract_verdict_or_wait(error)
        if isinstance(issued, UnknownError):
            return unknown_response(issued)
        return _json_response(_issued_response(issued))

    @agent.post(
        "/renew",
        response_model=IssuedCertificateResponse,
        responses={503: {"model": EnrollmentObservationReply}},
    )
    @operator_acceptance(ReceiptPolicy.ENROLLMENT_ISSUE)
    def renew(body: RenewRequest, request: Request) -> Response:
        identity = _authenticated_identity(request)
        _body_node_matches(body.node_id, identity)
        try:
            issued = _require_enrollment(required).renew(
                identity.node_id, identity.certificate_serial, body.csr.encode("ascii")
            )
        except UnicodeEncodeError:
            raise HTTPException(
                status_code=422, detail="CSR must be ASCII PEM"
            ) from None
        except (EnrollmentIssuanceUncertain, RenewalIssuanceUncertain) as error:
            return unknown_response(error)
        except (EnrollmentDenied, ValueError) as error:
            contract_verdict_or_wait(error)
        if isinstance(issued, UnknownError):
            return unknown_response(issued)
        return _json_response(_issued_response(issued))

    @agent.post(
        "/renew/activate",
        status_code=status.HTTP_204_NO_CONTENT,
        responses={503: {"model": EnrollmentObservationReply}},
    )
    @operator_acceptance(ReceiptPolicy.ENROLLMENT_ACTIVATE)
    def activate(body: ActivateRequest, request: Request) -> Response:
        identity = _authenticated_identity(request)
        _body_node_matches(body.node_id, identity)
        try:
            outcome = _require_enrollment(required).activate(
                identity.node_id,
                identity.certificate_serial,
                body.generation,
            )
        except (EnrollmentDenied, ValueError) as error:
            contract_verdict_or_wait(error)
        if isinstance(outcome, UnknownError):
            return unknown_response(outcome)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

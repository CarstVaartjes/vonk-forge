"""Api: application concerns."""

from __future__ import annotations

import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast

from fastapi import (
    Depends,
    FastAPI,
)
from sqlalchemy.orm import Session, sessionmaker

from vonk_agent_protocol.capability_reply import ControllerCapability
from vonk_control.agent_api.common import AgentApiServices, EnrollmentRateLimiter
from vonk_control.agent_api.routes import install_agent_routes
from vonk_control.api.common import JobQueue
from vonk_control.api.errors import install_error_handlers
from vonk_control.api.middleware import install_request_boundaries
from vonk_control.api.roles import make_actor_dependency
from vonk_control.api.routes_activity import register_activity_routes
from vonk_control.api.routes_jobs import register_job_routes
from vonk_control.api.routes_platform import register_platform_routes
from vonk_control.artifact_jobs.api import install_artifact_job_routes
from vonk_control.artifact_jobs.service import ArtifactJobService
from vonk_control.auth import BearerTokens, CursorCodec
from vonk_control.auth_api import install_auth_routes
from vonk_control.capabilities import RecoveringService
from vonk_control.catalog.api import install_catalog_routes
from vonk_control.cli_update_contract import install_cli_update_contract_routes
from vonk_control.failures.evidence import FailureEvidenceService
from vonk_control.failures.evidence_api import install_failure_evidence_routes
from vonk_control.fleet_profiles.api import install_fleet_profile_routes
from vonk_control.fleet_profiles.application_cancel_api import (
    install_profile_application_cancel_route,
)
from vonk_control.gateway.app_images import install_app_image_routes
from vonk_control.gateway.app_jobs import install_app_job_routes
from vonk_control.gateway.app_model_list import install_app_model_list_routes
from vonk_control.gateway.app_videos import install_app_video_routes
from vonk_control.gateway.app_voices import install_app_voice_routes
from vonk_control.gateway.client_voices import (
    ClientVoiceService,
    default_client_voice_service,
    voice_blob_root_for_sessions,
)
from vonk_control.gateway.download_links import ArtifactDownloadLinkCodec
from vonk_control.gateway.keys import GatewayKeyService, install_gateway_key_routes
from vonk_control.installations.reconciliation_api import (
    install_installation_reconciliation_routes,
)
from vonk_control.metrics.prometheus_api import PrometheusReader
from vonk_control.metrics.registry import MetricsRegistry
from vonk_control.model_cache.api import install_model_operator_routes
from vonk_control.observation.platform import PlatformObserver, api_only_capture
from vonk_control.operation_api.contracts import (
    OperationApiServices,
    bounded_error_responses,
)
from vonk_control.operator_acceptance.resolution import (
    ControllerAPIRoute,
    OperatorReceiptResolver,
)
from vonk_control.operator_projection_api.services import FleetOperatorServices
from vonk_control.recipe_image_availability.api import install_recipe_operator_routes
from vonk_control.run_switch_operations.service import RunSwitchOperationService
from vonk_control.security.browser_auth import BrowserAuthService


def create_app(
    *,
    jobs: JobQueue,
    tokens: BearerTokens,
    fleet_projection: Any | None = None,
    fleet_services: FleetOperatorServices | None = None,
    failure_evidence: FailureEvidenceService | None = None,
    fleet_stream: Any | None = None,
    library_projection: Any | None = None,
    now: Callable[[], int] = lambda: int(time.time()),
    metrics: MetricsRegistry | None = None,
    prometheus: PrometheusReader | None = None,
    prometheus_url: str | None = None,
    metrics_token: str | Callable[[], str] | None = None,
    metrics_refresh: Callable[[], None] | None = None,
    agent: AgentApiServices | None = None,
    trusted_agent_proxy_auth: bytes | Callable[[], bytes] = b"",
    enrollment_rate_limiter: EnrollmentRateLimiter | None = None,
    operations: OperationApiServices | None = None,
    managed_catalog_sync: Any | None = None,
    run_switch_operations: RunSwitchOperationService | None = None,
    artifact_jobs: ArtifactJobService | None = None,
    fleet_profiles: Any | None = None,
    browser_auth: BrowserAuthService | None = None,
    model_cache: Any | None = None,
    recipe_image_availability: Any | None = None,
    gateway_keys: GatewayKeyService | None = None,
    client_voices: ClientVoiceService | None = None,
    sessions: sessionmaker[Session] | None = None,
    gateway_transport: Any | None = None,
    download_links: ArtifactDownloadLinkCodec | None = None,
    control_hostname: str | None = None,
    lifespan: Any | None = None,
    platform_observer: PlatformObserver | None = None,
) -> FastAPI:
    prometheus = prometheus or PrometheusReader(prometheus_url)

    @asynccontextmanager
    async def monitoring_lifespan(app: FastAPI) -> AsyncGenerator[None]:
        async with prometheus.lifespan():
            if lifespan is None:
                yield
            else:
                async with lifespan(app):
                    yield

    app = FastAPI(
        title="Vonk Forge Control",
        version="1.0",
        # The schema is generated from app.openapi() into the committed
        # clients; nothing reads it from a running Controller, so it is not
        # served.
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
        responses=bounded_error_responses(422, 429, 500, 503),
        lifespan=monitoring_lifespan,
    )
    app.router.route_class = ControllerAPIRoute

    cursor_codec = cast(
        CursorCodec,
        RecoveringService(
            ControllerCapability.CURSOR_AUTH,
            CursorCodec,
            tokens.cursor_codec,
            lambda: datetime.now(UTC),
        ),
    )

    install_error_handlers(app)

    install_request_boundaries(
        app,
        agent=agent,
        trusted_agent_proxy_auth=trusted_agent_proxy_auth,
        metrics=metrics,
    )

    actor = make_actor_dependency(tokens=tokens, browser_auth=browser_auth, now=now)

    install_agent_routes(
        app,
        services=agent,
        enrollment_rate_limiter=enrollment_rate_limiter,
    )
    authenticated_actor = Depends(actor)

    if browser_auth is not None:
        install_auth_routes(app, browser_auth, authenticated_actor)

    install_catalog_routes(
        app,
        actor_dependency=authenticated_actor,
        managed_sync=managed_catalog_sync,
    )
    install_fleet_profile_routes(
        app,
        actor_dependency=authenticated_actor,
        profiles=fleet_profiles,
        operations=operations,
    )
    install_profile_application_cancel_route(
        app,
        actor_dependency=authenticated_actor,
        profiles=fleet_profiles,
    )
    install_gateway_key_routes(
        app, actor_dependency=authenticated_actor, service=gateway_keys
    )
    install_app_image_routes(
        app,
        sessions=sessions,
        gateway_keys=gateway_keys,
        artifact_jobs=artifact_jobs,
    )
    if client_voices is None and sessions is not None and gateway_keys is not None:
        blob_root = voice_blob_root_for_sessions(sessions)
        if blob_root is not None:
            client_voices = default_client_voice_service(sessions, blob_root=blob_root)
    install_app_model_list_routes(
        app,
        sessions=sessions,
        gateway_keys=gateway_keys,
        client_voices=client_voices,
        transport=gateway_transport,
    )
    install_app_voice_routes(
        app,
        sessions=sessions,
        gateway_keys=gateway_keys,
        client_voices=client_voices,
        transport=gateway_transport,
    )
    install_app_video_routes(
        app,
        sessions=sessions,
        gateway_keys=gateway_keys,
        artifact_jobs=artifact_jobs,
        download_links=download_links,
        control_hostname=control_hostname,
        now=now,
    )
    install_app_job_routes(
        app,
        sessions=sessions,
        gateway_keys=gateway_keys,
        artifact_jobs=artifact_jobs,
        download_links=download_links,
        control_hostname=control_hostname,
        now=now,
    )
    install_failure_evidence_routes(
        app,
        actor_dependency=authenticated_actor,
        service=failure_evidence,
    )
    install_artifact_job_routes(
        app,
        actor_dependency=authenticated_actor,
        service=artifact_jobs,
    )
    install_model_operator_routes(
        app,
        actor_dependency=authenticated_actor,
        service=model_cache,
    )

    install_recipe_operator_routes(
        app,
        actor_dependency=authenticated_actor,
        service=recipe_image_availability,
    )
    install_installation_reconciliation_routes(
        app,
        actor_dependency=authenticated_actor,
        operations=run_switch_operations,
    )

    install_cli_update_contract_routes(
        app,
        actor_dependency=authenticated_actor,
        capture=api_only_capture
        if platform_observer is None
        else platform_observer.capture,
    )

    register_platform_routes(
        app,
        authenticated_actor=authenticated_actor,
        platform_observer=platform_observer,
        metrics=metrics,
        metrics_refresh=metrics_refresh,
        metrics_token=metrics_token,
    )

    activity_detail = register_activity_routes(
        app,
        authenticated_actor=authenticated_actor,
        fleet_stream=fleet_stream,
        fleet_projection=fleet_projection,
        fleet_services=fleet_services,
        library_projection=library_projection,
        prometheus=prometheus,
        failure_evidence=failure_evidence,
    )

    register_job_routes(
        app,
        authenticated_actor=authenticated_actor,
        activity_detail=activity_detail,
        cursor_codec=cursor_codec,
        operations=operations,
        jobs=jobs,
        failure_evidence=failure_evidence,
    )

    receipts = OperatorReceiptResolver(
        agent=agent,
        jobs=jobs,
        profiles=fleet_profiles,
        models=model_cache,
        recipes=recipe_image_availability,
        artifacts=artifact_jobs,
        fleet=fleet_projection,
        fleet_services=fleet_services,
        keys=gateway_keys,
        installations=run_switch_operations,
    )
    receipts.bind(app)
    return app

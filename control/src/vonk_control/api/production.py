"""Api: production concerns."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from vonk_forge_contracts.memory_admission import PLATFORM_MEMORY_FLOOR_BYTES

import vonk_control
from vonk_agent_protocol.capability_reply import ControllerCapability
from vonk_agent_protocol.outcome import UnknownError, UnknownOutcomeError
from vonk_control.agent_jobs.contracts import controller_result_consumer
from vonk_control.agent_services import build_agent_services
from vonk_control.agent_upgrades.availability import UpgradeAvailability
from vonk_control.agent_upgrades.service import AgentUpgradeService
from vonk_control.api.application import create_app
from vonk_control.api.common import _LOGGER, SpaFiles
from vonk_control.artifact_jobs.blob_store import ArtifactBlobStore
from vonk_control.artifact_jobs.service import ArtifactJobService
from vonk_control.auth import CursorCodec
from vonk_control.availability_production.production import (
    build_recipe_image_availability,
)
from vonk_control.bounded_retry import REQUEST_PAUSES
from vonk_control.capabilities import CapabilityRegistry, CapabilityUnavailableError
from vonk_control.catalog.service import CatalogService
from vonk_control.catalog.sync import (
    ManagedRecipeCatalogSyncService,
    catalog_sync_failure_reason,
)
from vonk_control.cluster_mappings import ClusterMappingService
from vonk_control.compose_bundle import compose_bundle
from vonk_control.db.connections import build_engine, session_factory
from vonk_control.distribution_executor.preparation import (
    CompositeDistributionPhaseExecutor,
)
from vonk_control.execution_plan.service import ControllerExecutionPlanService
from vonk_control.failures.evidence import FailureEvidenceService
from vonk_control.fleet_events.outbox import FleetEventRepository
from vonk_control.fleet_events.stream import FleetStream
from vonk_control.fleet_profiles.factory import build_production_fleet_profile_service
from vonk_control.fleet_projection.service import FleetProjection
from vonk_control.gateway.client_voices import ClientVoiceService
from vonk_control.gateway.download_links import ArtifactDownloadLinkCodec
from vonk_control.gateway.keys import (
    GatewayKeyError,
    GatewayKeyService,
    keep_default_key,
)
from vonk_control.gateway.route_grants import recipe_key_routes
from vonk_control.gateway.route_runtime import (
    AtomicRouteBundlePublisher,
    FileSupervisorAcknowledger,
)
from vonk_control.install_admission.service import InstallAdmissionService
from vonk_control.inventory.repository import INVENTORY_MAX_AGE_SECONDS
from vonk_control.jobs.queue import JobService
from vonk_control.library.assessment import LibraryAssessment
from vonk_control.library_projection.service import LibraryProjection
from vonk_control.logging import configure_controller_logging, log_event, redact_text
from vonk_control.metrics.certificates import CERTIFICATE_FILES
from vonk_control.metrics.registry import (
    MetricsRegistry,
    OperationalMetricsCollector,
    read_runnable_job_ages,
)
from vonk_control.model_cache.api import register_model_cache_operation_provider
from vonk_control.model_cache.service import FleetUninstaller, ModelCacheService
from vonk_control.models.jobs import Job
from vonk_control.observation.platform import PlatformObserver
from vonk_control.operation_api.durable import durable_operation_services
from vonk_control.operator_projection_api.wiring import build_fleet_operator_services
from vonk_control.presence import ManagementAddressPolicy
from vonk_control.recipe_builds.service import RecipeBuildService
from vonk_control.recipe_operations.operation_worker import RecipeOperationWorker
from vonk_control.recipe_operations.service import RecipeOperationService
from vonk_control.recipe_routes.publisher import AtomicRecipeRoutePublisher
from vonk_control.recipe_routes.service import RecipeRouteService
from vonk_control.run_switch_operations.service import RunSwitchOperationService
from vonk_control.runs.admission import RunAdmissionService
from vonk_control.runtime_image_preparation.preparation import (
    make_runtime_image_receipt_preparer,
    stored_runtime_image_resolver,
)
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_control.runtime_image_preparation.transport import OciLayoutImageTransport
from vonk_control.security.browser_auth import BrowserAuthService, SessionBearerTokens
from vonk_control.settings import (
    AGENT_RELEASE_API_URL,
    ARTIFACT_JOB_RETENTION_SECONDS,
    ARTIFACT_JOB_STORAGE_MAX_BYTES,
    DISTRIBUTED_START_TIMEOUT_SECONDS,
    FREE_SPACE_FOR_COLOCATED_SERVICES_FRACTION,
    GATEWAY_VOICE_STORAGE_MAX_BYTES,
    MODEL_CACHE_MAX_DOWNLOAD_STREAMS,
    MODEL_CACHE_PARALLEL_DOWNLOADS,
    RECIPE_IMAGE_PARALLEL_PREPARATIONS,
    RECIPE_LIBRARY_SYNC_INTERVAL_SECONDS,
    WORKER_MEMORY_REPORT_MAX_AGE_SECONDS,
    Settings,
)
from vonk_control.source_bundles import DatabaseSourceBundleStore
from vonk_control.telemetry.samples import TelemetryRepository
from vonk_control.worker.memory import (
    read_worker_memory_report,
    worker_memory_report_path,
)


class LibraryObservations:
    """Keep the API's in-memory library view current.

    The worker owns the catalog sync and the API only reads what it applied: a
    newly finished sync run is noticed on the next tick and the library is
    re-read at once. Without one, the library (with its storage bytes) is
    observed again every ``interval_seconds``. A failed read waits for the
    next sync or the next interval, never the next tick.
    """

    def __init__(
        self,
        library: LibraryProjection,
        last_sync: Callable[[], object],
        *,
        interval_seconds: float,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._library = library
        self._last_sync = last_sync
        self._interval = interval_seconds
        self._monotonic = monotonic
        self._seen: object = None
        self._next_full = monotonic()

    def tick(self) -> None:
        try:
            now = self._monotonic()
            marker = self._last_sync()
            if marker == self._seen and now < self._next_full:
                return
            self._next_full = now + self._interval
            self._seen = marker
            self._library.refresh_catalog()
        except Exception as error:  # noqa: BLE001 - this loop is the only owner; it must keep running
            _LOGGER.warning(
                "library observation unavailable: %s",
                catalog_sync_failure_reason(error),
            )


def observe_default_key(ensure_default: Callable[[], bool | UnknownError]) -> None:
    """One periodic default-key observation; it heals after ``keep_default_key`` ends."""
    try:
        observed = ensure_default()
    except Exception as error:  # noqa: BLE001 - this loop is the only owner; it must keep running
        _LOGGER.warning(
            "default gateway key observation unavailable: %s",
            catalog_sync_failure_reason(error),
        )
    else:
        if isinstance(observed, UnknownError):
            _LOGGER.warning("default gateway key observation: %s", observed.reason)


async def _keep_recipe_routes(
    routes: RecipeOperationWorker,
    gateway_keys: GatewayKeyService,
    stop: asyncio.Event,
    *,
    interval_seconds: float = 5.0,
) -> None:
    """Recover route/grant effects from durable intent independently of catalog sync."""

    def reconcile() -> None:
        routes.reconcile_routes()
        try:
            observed = gateway_keys.reconcile_route_grants()
            if isinstance(observed, UnknownError):
                _LOGGER.warning("gateway route grants waiting: %s", observed.reason)
        except (
            CapabilityUnavailableError,
            GatewayKeyError,
            HTTPException,
            OSError,
            SQLAlchemyError,
        ):
            _LOGGER.exception(
                "gateway route grants unavailable; next check in %ss", interval_seconds
            )

    await _keep(
        "route reconciliation", reconcile, stop, interval_seconds=interval_seconds
    )


async def _keep(
    name: str,
    reconcile: Callable[[], None],
    stop: asyncio.Event,
    *,
    interval_seconds: float,
) -> None:
    """Run ``reconcile`` in a thread every ``interval_seconds`` until ``stop``."""
    if interval_seconds <= 0:
        raise ValueError(f"{name} interval must be positive")
    loop = asyncio.get_running_loop()
    completion: asyncio.Future[None] = loop.create_future()
    task: asyncio.Task[None] | None = None
    timer: asyncio.TimerHandle | None = None

    async def tick() -> None:
        await asyncio.to_thread(reconcile)

    def completed(finished: asyncio.Task[None]) -> None:
        nonlocal timer
        if completion.done():
            return
        if finished.cancelled():
            completion.cancel()
            return
        error = finished.exception()
        if error is not None:
            _LOGGER.error(
                "%s task failed",
                name,
                exc_info=(type(error), error, error.__traceback__),
            )
            completion.set_exception(error)
        elif stop.is_set():
            completion.set_result(None)
        else:
            # One finite turn completes before the next timer is armed.
            timer = loop.call_later(interval_seconds, dispatch)

    def dispatch() -> None:
        nonlocal task
        if stop.is_set():
            completion.set_result(None)
            return
        task = asyncio.create_task(tick())
        task.add_done_callback(completed)

    try:
        dispatch()
        await completion
    finally:
        if timer is not None:
            timer.cancel()
        if task is not None:
            task.cancel()


async def _close_model_cache(model_cache: ModelCacheService) -> None:
    """Bound shutdown checkpoint retries; durable transfers resume on restart."""

    for attempt in range(len(REQUEST_PAUSES) + 1):
        try:
            await asyncio.wait_for(asyncio.to_thread(model_cache.close), timeout=5.0)
            return
        except TimeoutError:
            # The checkpoint still owns its executor. Never dispatch another
            # close against the same resource while the first is unresolved.
            _LOGGER.warning("Controller model cache checkpoint observation expired")
            return
        except UnknownOutcomeError as error:
            log_event(
                _LOGGER,
                "model_cache.shutdown_checkpoint_deferred",
                service="control-api",
                attempt=attempt + 1,
                detail=redact_text(error),
                resume="Controller restart"
                if attempt == len(REQUEST_PAUSES)
                else "next shutdown attempt",
            )
        if attempt < len(REQUEST_PAUSES):
            await asyncio.sleep(REQUEST_PAUSES[attempt])


def production_app(settings: Settings | None = None) -> FastAPI:
    configure_controller_logging()
    capabilities = CapabilityRegistry()

    if settings is None:
        settings = Settings.from_env_and_secrets()
    sessions = session_factory(build_engine(settings.database_url, component="api"))
    # Planning, profile choices, and preparation share the same managed OCI root.
    runtime_image_storage = capabilities.guard(
        ControllerCapability.RUNTIME_IMAGE_STORAGE,
        FilesystemRuntimeImageStorage,
        lambda: FilesystemRuntimeImageStorage(settings.agent_artifact_root),
    )

    def clock() -> datetime:
        return datetime.now(UTC)

    browser_auth = capabilities.guard(
        ControllerCapability.BROWSER_AUTH,
        BrowserAuthService,
        lambda: BrowserAuthService(sessions, clock=clock),
    )
    token_codec = capabilities.guard(
        ControllerCapability.TOKEN_AUTH,
        SessionBearerTokens,
        lambda: SessionBearerTokens(browser_auth, settings.token_signing_key),
    )
    cursor_codec = capabilities.guard(
        ControllerCapability.CURSOR_AUTH,
        CursorCodec,
        token_codec.cursor_codec,
    )
    job_service = JobService(sessions, clock=clock)
    database_bundles = DatabaseSourceBundleStore(sessions)
    telemetry_repository = TelemetryRepository(sessions, clock=clock)
    fleet_event_repository = FleetEventRepository(sessions, clock=clock)
    upgrade_availability = UpgradeAvailability(clock)
    visual_fleet = FleetProjection(
        sessions,
        clock=clock,
        events=fleet_event_repository,
        telemetry=telemetry_repository,
        agent_upgrade_available=upgrade_availability.reader,
    )
    visual_fleet_stream = FleetStream(
        fleet_event_repository,
        telemetry_repository,
        clock=clock,
    )
    metrics = MetricsRegistry()
    metrics.set_fleet_source(visual_fleet.read)
    metrics.set_engine_source(
        lambda: telemetry_repository.live_engine_readings(clock())
    )
    metrics.set_compose_bundle(compose_bundle())
    metrics.set_certificate_files(CERTIFICATE_FILES)
    operational_metrics = OperationalMetricsCollector(
        metrics,
        sessions,
        clock=clock,
    )

    # Filled below once the recipe lifecycle exists; the cache behind its guard
    # reads it when a fleet removal uninstalls.
    fleet_uninstaller = FleetUninstaller()

    def build_cache() -> ModelCacheService:
        return ModelCacheService(
            sessions,
            settings.model_cache_root,
            free_fraction=FREE_SPACE_FOR_COLOCATED_SERVICES_FRACTION,
            max_parallel_downloads=MODEL_CACHE_PARALLEL_DOWNLOADS,
            max_download_streams=MODEL_CACHE_MAX_DOWNLOAD_STREAMS,
            clock=clock,
            huggingface_token_path=settings.huggingface_token_path,
            runtime_archive_available=runtime_image_storage.build_archive_available,
            fleet_uninstaller=fleet_uninstaller,
        )

    model_cache = capabilities.guard(
        ControllerCapability.MODEL_CACHE,
        ModelCacheService,
        build_cache,
        initialize=lambda cache: cache.resume_operations(),
    )

    agent_services = build_agent_services(
        settings,
        sessions,
        clock,
        model_cache=model_cache,
        capabilities=capabilities,
    )
    runtime_image_transport = OciLayoutImageTransport()
    prepare_runtime_image_receipt = make_runtime_image_receipt_preparer(
        runtime_image_storage,
        runtime_image_transport,
        clock=clock,
    )

    execution_plans = ControllerExecutionPlanService(
        model_cache,
        runtime_image_resolver=stored_runtime_image_resolver(runtime_image_storage),
    )

    recipe_route_runtime = capabilities.guard(
        ControllerCapability.ROUTE_PUBLISHER,
        AtomicRouteBundlePublisher,
        lambda: AtomicRouteBundlePublisher(
            Path("/routes"),
            await_supervisor_ack=FileSupervisorAcknowledger(
                Path("/supervisor/ack.json"), clock=clock
            ),
        ),
    )
    gateway_keys = capabilities.guard(
        ControllerCapability.GATEWAY_KEYS,
        GatewayKeyService,
        lambda: GatewayKeyService(
            route_grants=lambda models, runs: recipe_key_routes(
                sessions, models, include_run_ids=runs
            )
        ),
        check=lambda service: service.check_health(),
    )

    client_voices = ClientVoiceService(
        sessions,
        ArtifactBlobStore(
            settings.state_path / "gateway-voices" / "blobs",
            max_stored_bytes=GATEWAY_VOICE_STORAGE_MAX_BYTES,
        ),
    )
    recipe_routes = capabilities.guard(
        ControllerCapability.RECIPE_ROUTES,
        RecipeRouteService,
        lambda: RecipeRouteService(
            sessions,
            publisher=AtomicRecipeRoutePublisher(recipe_route_runtime),
            prepare_key_routes=gateway_keys.prepare_recipe_routes,
            management_policy=ManagementAddressPolicy.parse(
                settings.management_cidrs,
                forbidden_cidrs=settings.direct_fabric_cidrs,
            ),
            clock=clock,
        ),
    )
    recipe_builds = RecipeBuildService(
        sessions,
        bundles=database_bundles,
        inventory_max_age=INVENTORY_MAX_AGE_SECONDS,
        build_archive_available=runtime_image_storage.build_archive_available,
        prepared_builds=runtime_image_storage.find_build,
    )
    recipe_operations = RecipeOperationService(
        sessions,
        install_admission=InstallAdmissionService(
            sessions,
            inventory_max_age=INVENTORY_MAX_AGE_SECONDS,
            disk_floor_bytes=10_000_000_000,
            compiled_plan_provider=execution_plans.compile_installation,
        ),
        run_admission=RunAdmissionService(
            sessions,
            inventory_max_age=INVENTORY_MAX_AGE_SECONDS,
            memory_floor_bytes=PLATFORM_MEMORY_FLOOR_BYTES,
        ),
        agent_jobs=agent_services.operations,
        clock=clock,
        route_publications=recipe_routes,
        builds=recipe_builds,
        mappings=ClusterMappingService(sessions),
        distributed_start_timeout_seconds=DISTRIBUTED_START_TIMEOUT_SECONDS,
    )
    fleet_uninstaller.lifecycle = recipe_operations
    run_switch_operations = RunSwitchOperationService(
        sessions,
        memory_floor_bytes=PLATFORM_MEMORY_FLOOR_BYTES,
        lifecycle=recipe_operations,
        clock=clock,
        mappings=ClusterMappingService(sessions),
        model_cache=model_cache,
        build_archive_available=runtime_image_storage.build_archive_available,
        artifact_phase_executor=CompositeDistributionPhaseExecutor(
            sessions,
            agent_services.operations,
            agent_services.distribution,
            model_cache=model_cache,
            runtime_image_preparer=prepare_runtime_image_receipt,
            clock=clock,
        ),
    )
    visual_library = LibraryProjection(
        sessions,
        model_storage=model_cache.model_storage,
        cursors=cursor_codec,
        clock=clock,
        runtime_archive_available=runtime_image_storage.build_archive_available,
        # The Library reports stored images; it never gates on them. Recent
        # answers are reused so a read does not re-walk network storage.
        image_present_ttl_seconds=30.0,
        image_absent_ttl_seconds=5.0,
        assessment=LibraryAssessment(
            sessions,
            run_switch=run_switch_operations,
            model_cache=model_cache,
            clock=clock,
        ),
    )

    def build_artifact_jobs() -> ArtifactJobService:
        return ArtifactJobService(
            sessions,
            recipe_operations=recipe_operations,
            blob_store=ArtifactBlobStore(
                settings.state_path / "artifact-jobs" / "blobs",
                max_stored_bytes=ARTIFACT_JOB_STORAGE_MAX_BYTES,
            ),
            clock=clock,
            retention_seconds=ARTIFACT_JOB_RETENTION_SECONDS,
        )

    artifact_jobs = capabilities.guard(
        ControllerCapability.ARTIFACT_STORAGE,
        ArtifactJobService,
        build_artifact_jobs,
        initialize=lambda service: service.reconcile_storage(),
    )

    fleet_profiles = build_production_fleet_profile_service(
        sessions,
        clock=clock,
        run_switch_operations=run_switch_operations,
        cache_resolver=model_cache.resolve_latest_cached,
    )
    agent_upgrades = AgentUpgradeService(
        sessions,
        agent_services.operations,
        clock=clock,
        channel=settings.install_channel,
        release_api_url=AGENT_RELEASE_API_URL,
    )
    upgrade_availability.bind(agent_upgrades.current_package)

    agent_services.operations.set_result_consumer(
        controller_result_consumer(
            artifact_jobs=artifact_jobs.consume_agent_result,
            recipe_operations=recipe_operations.consume_agent_result,
            agent_upgrades=agent_upgrades.consume_agent_result,
        )
    )
    run_switch_operations.wake_on_child_end()

    def refresh_metrics() -> None:
        operational_metrics.refresh()
        now = datetime.now(UTC)
        metrics.set_worker_memory(
            read_worker_memory_report(
                worker_memory_report_path(settings.state_path),
                now=now,
                max_age_seconds=WORKER_MEMORY_REPORT_MAX_AGE_SECONDS,
            ),
            now,
        )
        now = datetime.now(UTC)
        with sessions() as session:
            job_counts = [
                (kind, state, count)
                for kind, state, count in session.execute(
                    select(Job.kind, Job.state, func.count()).group_by(
                        Job.kind, Job.state
                    )
                )
            ]
            metrics.replace_job_counts(job_counts)
            # Oldest queued work the worker queue could actually run now.  A job
            # deferred by a future ``next_action_at``, or one whose work is an
            # agent operation on a Spark, is a wait, not starvation.
            metrics.replace_runnable_job_ages(
                read_runnable_job_ages(session, now).items()
            )
        backup_marker = settings.state_path / "last-successful-backup.epoch"
        backup_completed_at: int | None = None
        if backup_marker.is_file() and not backup_marker.is_symlink():
            try:
                backup_completed_at = int(backup_marker.read_text().strip())
                if backup_completed_at < 0:
                    backup_completed_at = None
            except OSError, ValueError:
                pass
        metrics.set_backup_successful(successful=backup_completed_at is not None)
        metrics.set_backup_age(
            None
            if backup_completed_at is None
            else max(0, int(time.time()) - backup_completed_at)
        )
        restore_marker = settings.state_path / "last-backup-restore-verification.epoch"
        restore_completed_at: int | None = None
        if restore_marker.is_file() and not restore_marker.is_symlink():
            try:
                restore_completed_at = int(restore_marker.read_text().strip())
                if restore_completed_at < 0:
                    restore_completed_at = None
            except OSError, ValueError:
                pass
        metrics.set_backup_restore_verified(verified=restore_completed_at is not None)
        metrics.set_backup_restore_verification_age(
            None
            if restore_completed_at is None
            else max(0, int(time.time()) - restore_completed_at)
        )

    catalog_service = CatalogService(
        sessions,
        clock=clock,
        cursors=cursor_codec,
        source_bundles=database_bundles,
    )
    managed_catalog_sync = ManagedRecipeCatalogSyncService(
        sessions,
        catalog=catalog_service,
        clock=clock,
    )
    recipe_image_production = build_recipe_image_availability(
        sessions,
        settings=settings,
        recipe_builds=recipe_builds,
        recipe_operations=recipe_operations,
        model_cache=model_cache,
        clock=clock,
        max_parallel=RECIPE_IMAGE_PARALLEL_PREPARATIONS,
        storage=runtime_image_storage,
    )
    recipe_operations.bind_install_preparation(
        recipe_image_production.service.prepare_install
    )
    # A load asks for the preparation it needs instead of stopping at its absence.
    fleet_profiles.bind_preparation_starter(
        recipe_image_production.service.ensure_preparation,
        progress=recipe_image_production.service.preparation_progressed_at,
    )
    fleet_profiles.bind_preparation_canceller(
        recipe_image_production.service.cancel_profile_preparation
    )

    observations_stop = asyncio.Event()
    library_observations = LibraryObservations(
        visual_library,
        managed_catalog_sync.last_completed_at,
        interval_seconds=RECIPE_LIBRARY_SYNC_INTERVAL_SECONDS,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        capabilities.start_recovery()
        library_task = asyncio.create_task(
            _keep(
                "library observation",
                library_observations.tick,
                observations_stop,
                interval_seconds=5.0,
            )
        )
        route_task = asyncio.create_task(
            _keep_recipe_routes(
                RecipeOperationWorker(sessions, recipe_routes, clock=clock),
                gateway_keys,
                observations_stop,
            )
        )
        default_key_task = asyncio.create_task(
            keep_default_key(gateway_keys, observations_stop)
        )
        key_task = asyncio.create_task(
            _keep(
                "default gateway key",
                lambda: observe_default_key(gateway_keys.ensure_default),
                observations_stop,
                interval_seconds=RECIPE_LIBRARY_SYNC_INTERVAL_SECONDS,
            )
        )
        try:
            yield
        finally:
            observations_stop.set()
            await capabilities.stop_recovery()
            tasks = [default_key_task, key_task, route_task, library_task]
            for task in tasks:
                task.cancel()
            await asyncio.wait(tasks, timeout=5.0)
            try:
                await _close_model_cache(model_cache)
            except Exception:  # noqa: BLE001 -- remaining owners must still close
                _LOGGER.exception("Controller model cache cleanup deferred")
            for close in (
                recipe_image_production.close,
                agent_upgrades.close,
            ):
                try:
                    await asyncio.wait_for(asyncio.to_thread(close), timeout=5.0)
                except Exception:  # noqa: BLE001 -- each durable owner resumes independently on restart
                    _LOGGER.exception("Controller shutdown cleanup deferred")

    metrics_secret = capabilities.provider(
        ControllerCapability.METRICS_AUTH,
        str,
        lambda: settings.metrics_token,
    )
    proxy_secret = capabilities.provider(
        ControllerCapability.AGENT_PROXY_AUTH,
        bytes,
        lambda: settings.agent_proxy_auth,
    )
    app = create_app(
        platform_observer=PlatformObserver(
            sessions, clock=clock, capabilities=capabilities
        ),
        jobs=job_service,
        tokens=token_codec,
        fleet_projection=visual_fleet,
        fleet_stream=visual_fleet_stream,
        library_projection=visual_library,
        metrics=metrics,
        prometheus_url=settings.prometheus_url,
        metrics_token=metrics_secret.require_service,
        metrics_refresh=refresh_metrics,
        agent=(agent_services if settings.agent_runtime_enabled else None),
        trusted_agent_proxy_auth=proxy_secret.require_service,
        operations=register_model_cache_operation_provider(
            durable_operation_services(
                sessions,
                Path("/routes"),
                clock=clock,
                cursors=cursor_codec,
                operation_providers=(
                    fleet_profiles.operation_provider(),
                    run_switch_operations.activity_provider(),
                    recipe_image_production.service.update_activity_provider(),
                ),
                profile_endpoint_intent=fleet_profiles.endpoint_intent,
            ),
            model_cache,
        ),
        managed_catalog_sync=managed_catalog_sync,
        browser_auth=browser_auth,
        run_switch_operations=run_switch_operations,
        artifact_jobs=artifact_jobs,
        fleet_profiles=fleet_profiles,
        fleet_services=build_fleet_operator_services(
            agent_services=(agent_services if settings.agent_runtime_enabled else None),
            upgrades=agent_upgrades,
            sessions=sessions,
        ),
        failure_evidence=FailureEvidenceService(sessions),
        model_cache=model_cache,
        recipe_image_availability=recipe_image_production.service,
        gateway_keys=gateway_keys,
        client_voices=client_voices,
        route_bundle_root=Path("/routes"),
        sessions=sessions,
        download_links=ArtifactDownloadLinkCodec.from_signing_key(
            settings.token_signing_key
        ),
        control_hostname=settings.control_hostname,
        lifespan=lifespan,
    )
    app.state.capabilities = capabilities

    mount_admin_web(app)
    return app


def admin_web_root() -> Path:
    """The built admin UI ships at the package root, wherever this module lives."""
    return Path(vonk_control.__file__).resolve().parent / "web"


def mount_admin_web(app: FastAPI) -> None:

    web_root = admin_web_root()
    if not web_root.is_dir():
        log_event(
            _LOGGER,
            "admin_web.assets_missing",
            service="control-api",
            path=str(web_root),
            detail="the API serves without the UI",
        )
        return
    app.mount("/", SpaFiles(directory=web_root, html=True), name="admin-web")

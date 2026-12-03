"""A failing optional constructor cannot remove unrelated Controller routes."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime, timedelta
from threading import Event, Thread

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from tests.token_support import stored_cli_token
from vonk_agent_protocol.capability_reply import CapabilityReason, ControllerCapability
from vonk_control import capabilities
from vonk_control.api import production as api
from vonk_control.artifact_jobs import blob_store as artifact_blob_store
from vonk_control.capabilities import CapabilityRegistry, RecoveringService
from vonk_control.capability_contract import CapabilityAvailability
from vonk_control.gateway import route_runtime
from vonk_control.gateway.keys import GatewayKeyService
from vonk_control.model_cache.service import ModelCacheService
from vonk_control.model_primitives import Base
from vonk_control.observation.platform import PlatformObservation
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_control.settings import Settings


def _platform(client, headers) -> PlatformObservation:
    response = client.get("/api/platform", headers=headers)
    assert response.status_code == 200, response.text
    records = [json.loads(line) for line in response.content.splitlines()]
    payload = b"".join(base64.b64decode(record["data"]) for record in records[1:-1])
    return PlatformObservation.model_validate_json(payload)


def test_production_model_cache_reaches_its_fleet_uninstaller(
    tmp_path, monkeypatch, postgres_engine
) -> None:
    """Catches the uninstall owner bound on the capability proxy instead of the
    cache it constructs: production fleet removal then kept every installation
    ("Installation removal owner unavailable") and with it every model."""

    Base.metadata.create_all(postgres_engine)
    registry = CapabilityRegistry()
    monkeypatch.setattr(api, "CapabilityRegistry", lambda: registry)
    api.production_app(
        Settings(
            database_url=postgres_engine.url.render_as_string(hide_password=False),
            deployment_mode="test",
            management_cidrs="127.0.0.1/32",
            state_path=tmp_path / "state",
            secrets_root=tmp_path / "secrets",
            agent_artifact_root=tmp_path / "images",
            model_cache_root=tmp_path / "models",
        )
    )
    owner = next(item for item in registry._services if item._type is ModelCacheService)
    cache = owner.require_service()
    try:
        assert cache._fleet_uninstaller.lifecycle is not None
    finally:
        cache.close()


@pytest.mark.parametrize(
    ("service_type", "capability"),
    [
        (FilesystemRuntimeImageStorage, ControllerCapability.RUNTIME_IMAGE_STORAGE),
        (ModelCacheService, ControllerCapability.MODEL_CACHE),
        (artifact_blob_store.ArtifactBlobStore, ControllerCapability.ARTIFACT_STORAGE),
        (GatewayKeyService, ControllerCapability.GATEWAY_KEYS),
        (
            route_runtime.AtomicRouteBundlePublisher,
            ControllerCapability.ROUTE_PUBLISHER,
        ),
    ],
)
def test_production_constructor_fault_and_repair(
    tmp_path, monkeypatch, postgres_engine, service_type, capability
):
    # Catches eager startup construction, stale unavailable state, and reads
    # that secretly construct/retry a failed capability.

    Base.metadata.create_all(postgres_engine)
    now = [datetime.now(UTC)]
    registry = CapabilityRegistry(clock=lambda: now[0])
    monkeypatch.setattr(api, "CapabilityRegistry", lambda: registry)
    broken = [True]
    original = service_type.__init__
    original_gateway = GatewayKeyService.__init__
    original_publisher = route_runtime.AtomicRouteBundlePublisher.__init__

    def gateway(self, **kwargs):
        original_gateway(
            self,
            master_key=lambda: "test-master-key",
            transport=httpx2.MockTransport(
                lambda _request: httpx2.Response(200, json={"keys": []})
            ),
        )

    def publisher(self, *args, **kwargs):
        original_publisher(self, tmp_path / "routes", **kwargs)

    monkeypatch.setattr(api.GatewayKeyService, "__init__", gateway)
    monkeypatch.setattr(route_runtime.AtomicRouteBundlePublisher, "__init__", publisher)

    def constructor(self, *args, **kwargs):
        if broken[0]:
            raise OSError("injected construction fault")
        if service_type is route_runtime.AtomicRouteBundlePublisher:
            args = (tmp_path / "routes",)
        if service_type is GatewayKeyService:
            gateway(self, **kwargs)
        else:
            original(self, *args, **kwargs)

    monkeypatch.setattr(service_type, "__init__", constructor)
    settings = Settings(
        database_url=postgres_engine.url.render_as_string(hide_password=False),
        deployment_mode="test",
        management_cidrs="127.0.0.1/32",
        state_path=tmp_path / "state",
        secrets_root=tmp_path / "secrets",
        agent_artifact_root=tmp_path / "images",
        model_cache_root=tmp_path / "models",
    )
    app = api.production_app(settings)
    token = stored_cli_token(sessionmaker(bind=postgres_engine))
    headers = {"Authorization": f"Bearer {token}"}
    client = TestClient(app)
    registry.retry_due()
    status = next(
        item
        for item in _platform(client, headers).capabilities
        if item.capability == capability
    )
    assert status.availability == CapabilityAvailability.UNAVAILABLE
    assert status.next_attempt_at is not None
    assert client.get("/api/fleet", headers=headers).status_code == 200
    assert client.get("/api/profile", headers=headers).status_code == 200
    if capability != ControllerCapability.GATEWAY_KEYS:
        assert client.get("/api/key", headers=headers).status_code == 200
    assert _platform(client, headers).capabilities == registry.statuses()
    broken[0] = False
    now[0] += timedelta(seconds=61)
    registry.retry_due()
    status = next(
        item
        for item in _platform(client, headers).capabilities
        if item.capability == capability
    )
    assert status.availability == CapabilityAvailability.AVAILABLE
    assert status.reason is None
    assert client.get("/api/fleet", headers=headers).status_code == 200
    assert client.get("/api/profile", headers=headers).status_code == 200
    assert client.get("/api/key", headers=headers).status_code == 200
    # Release executors/clients without ever starting an unavailable service.
    for service in registry._services:
        value = service._value
        close = getattr(value, "close", None)
        if callable(close):
            close()


def test_guarded_method_binding_and_retry_rate():
    # Catches an eager bound-method lookup, duplicate construction, retry on
    # every read, and a permanent refusal after the input has been repaired.
    now = [datetime.now(UTC)]
    calls = [0]
    broken = [True]

    class Service:
        def __init__(self):
            calls[0] += 1
            if broken[0]:
                raise ValueError

        def issue(self) -> int:
            return 7

    registry = CapabilityRegistry(clock=lambda: now[0])
    service = registry.guard(
        ControllerCapability.CERTIFICATE_AUTHORITY, Service, Service
    )
    issue = service.issue
    assert calls[0] == 0
    registry.retry_due()
    for _ in range(3):
        with pytest.raises(Exception) as _ending:
            issue()
    assert calls[0] == 1
    broken[0] = False
    now[0] += timedelta(seconds=1)
    registry.retry_due()
    assert issue() == 7
    assert calls[0] == 2


def test_health_outage_recovers_without_reconstructing_or_replaying_effects():
    now = [datetime.now(UTC)]
    healthy = [True]
    effects = [0]
    constructions = [0]

    class Service:
        def __init__(self):
            constructions[0] += 1

        def issue(self):
            effects[0] += 1

    registry = CapabilityRegistry(clock=lambda: now[0])
    service = registry.guard(
        ControllerCapability.GATEWAY_KEYS,
        Service,
        Service,
        check=lambda _service: healthy[0],
    )
    registry.retry_due()
    service.issue()
    healthy[0] = False
    now[0] += timedelta(seconds=30)
    registry.retry_due()
    with pytest.raises(Exception) as _ending:
        service.issue()
    assert effects[0] == 1
    healthy[0] = True
    now[0] += timedelta(seconds=1)
    registry.retry_due()
    service.issue()
    assert effects[0] == 2
    assert constructions[0] == 1


def test_background_recovery_is_independent_of_reads_and_requests():

    async def scenario():
        healthy = [False]
        registry = CapabilityRegistry()
        registry.guard(
            ControllerCapability.GATEWAY_KEYS,
            object,
            object,
            check=lambda _value: healthy[0],
        )
        registry.start_recovery()
        try:
            # One scheduler deadline covers construction failure and repair.
            deadline = asyncio.get_running_loop().time() + 30
            while registry.statuses()[0].reason == CapabilityReason.INITIALIZING:
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.01)
            assert (
                registry.statuses()[0].availability
                == CapabilityAvailability.UNAVAILABLE
            )
            healthy[0] = True
            while (
                registry.statuses()[0].availability != CapabilityAvailability.AVAILABLE
            ):
                assert asyncio.get_running_loop().time() < deadline
                await asyncio.sleep(0.01)
        finally:
            await registry.stop_recovery()

    asyncio.run(scenario())


def test_initializer_retry_reuses_owned_resources_and_shutdown_does_not_construct():
    now = [datetime.now(UTC)]
    broken = [True]
    constructed = [0]
    initialized = [0]
    closed = [0]

    class Service:
        def __init__(self):
            constructed[0] += 1

        def close(self):
            closed[0] += 1

    def initialize(service):
        initialized[0] += 1
        if broken[0]:
            raise OSError

    registry = CapabilityRegistry(clock=lambda: now[0])
    service = registry.guard(
        ControllerCapability.MODEL_CACHE, Service, Service, initialize=initialize
    )
    registry.retry_due()
    assert constructed[0] == initialized[0] == 1
    broken[0] = False
    now[0] += timedelta(seconds=1)
    registry.retry_due()
    assert constructed[0] == 1
    assert initialized[0] == 2
    service.close()
    assert closed[0] == 1
    unopened = registry.guard(ControllerCapability.ARTIFACT_STORAGE, Service, Service)
    unopened.close()
    assert constructed[0] == 1


@pytest.mark.parametrize("boundary", ["factory", "initializer", "health"])
def test_hung_construction_releases_owner_and_fences_late_result(boundary, monkeypatch):
    """Catches a timeout that leaves the lock owned or publishes a stale result."""

    threads = []

    def worker(**kwargs):
        thread = Thread(**kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(capabilities, "Thread", worker)

    now = [datetime.now(UTC)]
    entered = Event()
    release = Event()
    finished = Event()
    calls = [0]
    first = object()
    fresh = object()

    def hang():
        entered.set()
        assert release.wait(timeout=30)

    def factory():
        calls[0] += 1
        if calls[0] == 1:
            if boundary == "factory":
                hang()
            return first
        return fresh

    def initialize(value):
        if value is first and boundary == "initializer":
            hang()

    def health(value):
        if value is first and boundary == "health":
            hang()
        if value is first:
            finished.set()
        return True

    owner = RecoveringService(
        ControllerCapability.MODEL_CACHE,
        object,
        factory,
        lambda: now[0],
        initialize=initialize,
        check=health,
        construction_timeout_seconds=0.05,
    )
    try:
        owner.attempt_construction()
        assert entered.wait(timeout=30)
        # The constructor is still blocked: the caller returned without it.
        assert threads[0].is_alive()
        assert owner._lock.acquire(blocking=False)
        owner._lock.release()
        assert owner.status.next_attempt_at is not None
        for _ in range(20):
            now[0] += timedelta(seconds=61)
            owner.attempt_construction(wait=False)
        # The timed-out dependency remains blocked: repeated observations must
        # not create more executors or replay initialization effects.
        assert len(threads) == 1
        assert calls[0] == 1
        independent = RecoveringService(
            ControllerCapability.GATEWAY_KEYS,
            object,
            lambda: fresh,
            lambda: now[0],
        )
        assert independent.require_service() is fresh
        release.set()
        assert finished.wait(timeout=30)
        threads[0].join(timeout=30)
        assert not threads[0].is_alive()
        now[0] += timedelta(seconds=61)
        owner.attempt_construction()
        assert owner.require_service() is first
        assert calls[0] == 1
    finally:
        release.set()


def test_executor_start_failure_recovers_without_request_or_status_read(
    monkeypatch,
):
    """Catches a failed dispatch consuming the last automatic retry timer."""

    async def scenario():
        attempts = 0
        completed = Event()

        class Service:
            def __init__(self):
                completed.set()

        class FailedStart:
            def start(self):
                raise OSError("executor capacity unavailable")

        def worker(**kwargs):
            nonlocal attempts
            attempts += 1
            return FailedStart() if attempts == 1 else Thread(**kwargs)

        monkeypatch.setattr(capabilities, "Thread", worker)
        registry = CapabilityRegistry()
        owner = registry.provider(ControllerCapability.MODEL_CACHE, Service, Service)
        registry.start_recovery()
        try:
            assert await asyncio.to_thread(completed.wait, 5)
            assert attempts == 2
            for _ in range(100):
                if owner.status.availability == CapabilityAvailability.AVAILABLE:
                    break
                await asyncio.sleep(0.01)
            assert owner.status.availability == CapabilityAvailability.AVAILABLE
            owner.attempt_construction()
            assert isinstance(owner.require_service(), Service)
        finally:
            await registry.stop_recovery()

        def request():
            return owner.require_service()

        assert isinstance(request(), Service)

    asyncio.run(scenario())


def test_cold_method_invocation_waits_for_its_bounded_constructor(monkeypatch):
    """Catches a healthy cold facade racing its constructor and refusing wiring."""

    release = Event()

    class ConstructionDone(Event):
        def wait(self, timeout=None):
            release.set()
            return super().wait(timeout=timeout)

    class Service:
        def issue(self):
            return 7

    def factory():
        assert release.wait(timeout=30)
        return Service()

    monkeypatch.setattr(capabilities, "Event", ConstructionDone)
    registry = CapabilityRegistry()
    service = registry.guard(ControllerCapability.MODEL_CACHE, Service, factory)
    try:
        assert service.issue() == 7
        assert service.issue() == 7
    finally:
        release.set()

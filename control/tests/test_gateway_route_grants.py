"""Published contract route grants, exercised against the real database."""

import asyncio

import httpx2
import pytest
from sqlalchemy import event, inspect
from sqlalchemy.exc import SQLAlchemyError
from vonk_forge_contracts import document_sha256

from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.state_machines import RouteState
from vonk_control.api.production import _keep_recipe_routes
from vonk_control.gateway.keys import GatewayKeyService
from vonk_control.gateway.keys_contract import GatewayKeyCreated
from vonk_control.gateway.route_grants import (
    BASE_KEY_ROUTES,
    NATIVE_INFERENCE_ROUTES,
    GatewayInferenceRoute,
    recipe_key_routes,
    require_existing_recipe_routes,
)
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation
from vonk_control.recipe_operations.operation_worker import RecipeOperationWorker
from vonk_control.recipe_routes.shared import RecipeRouteNotReady

from .recipe_routes_support import NOW, _recipe_run, setup
from .test_gateway_keys import MASTER, FakeLiteLlm


def test_native_grants_follow_published_accepted_recipe_and_public_alias(
    tmp_path, postgres_engine
):
    service, _, _, run_id = setup(
        tmp_path,
        engine=postgres_engine,
        run_alias="public-d3",
        settings={
            "kind": "decision",
            "context_tokens": {"value": 1024, "change_effect": "restart"},
        },
    )
    sessions = service.sessions
    assert recipe_key_routes(sessions, []) == [
        GatewayInferenceRoute.OPENAI,
        GatewayInferenceRoute.MODEL_INFO,
        GatewayInferenceRoute.AUDIO_VOICES,
    ]
    with sessions.begin() as session:
        run = _recipe_run(session, run_id)
        run.route_state = RouteState.PENDING
    assert recipe_key_routes(sessions, ["public-d3"]) == [
        GatewayInferenceRoute.OPENAI,
        GatewayInferenceRoute.MODEL_INFO,
        GatewayInferenceRoute.AUDIO_VOICES,
        GatewayInferenceRoute.SYSTEMONE,
    ]
    with sessions.begin() as session:
        _recipe_run(session, run_id).route_state = RouteState.PUBLISHED
    assert recipe_key_routes(sessions, []) == [
        GatewayInferenceRoute.OPENAI,
        GatewayInferenceRoute.MODEL_INFO,
        GatewayInferenceRoute.AUDIO_VOICES,
        GatewayInferenceRoute.SYSTEMONE,
    ]
    assert recipe_key_routes(sessions, ["public-d3"]) == [
        GatewayInferenceRoute.OPENAI,
        GatewayInferenceRoute.MODEL_INFO,
        GatewayInferenceRoute.AUDIO_VOICES,
        GatewayInferenceRoute.SYSTEMONE,
    ]
    assert recipe_key_routes(sessions, ["qwen"]) == [
        GatewayInferenceRoute.OPENAI,
        GatewayInferenceRoute.MODEL_INFO,
        GatewayInferenceRoute.AUDIO_VOICES,
    ]
    with sessions.begin() as session:
        _recipe_run(session, run_id).route_state = RouteState.WITHDRAWN
    assert recipe_key_routes(sessions, []) == [
        GatewayInferenceRoute.OPENAI,
        GatewayInferenceRoute.MODEL_INFO,
        GatewayInferenceRoute.AUDIO_VOICES,
    ]


def _clone(session, row, **changes):
    """A copy of a row the test wrote, with a new id and the given changes."""
    values = {
        attribute.key: getattr(row, attribute.key)
        for attribute in inspect(type(row)).column_attrs
        if attribute.key != "id"
    }
    copy = type(row)(**{**values, **changes})
    session.add(copy)
    session.flush()
    return copy


def test_a_key_gets_every_native_route_its_running_models_serve(tmp_path):
    native_settings: dict[GatewayInferenceRoute, dict[str, object]] = {
        GatewayInferenceRoute.SYSTEMONE: {
            "kind": "decision",
            "context_tokens": {"value": 1024, "change_effect": "restart"},
        },
        GatewayInferenceRoute.DETECT: {"kind": "detection"},
    }
    assert set(native_settings) == set(NATIVE_INFERENCE_ROUTES)
    ordered_natives = list(NATIVE_INFERENCE_ROUTES)
    first_native = ordered_natives[0]
    service, _, _, run_id = setup(
        tmp_path,
        run_alias=f"public-{first_native.name.lower()}",
        settings=native_settings[first_native],
    )
    aliases: dict[GatewayInferenceRoute, str] = {
        first_native: f"public-{first_native.name.lower()}"
    }
    with service.sessions.begin() as session:
        first_run = _recipe_run(session, run_id)
        first_run.route_state = RouteState.PUBLISHED
        installation = session.get(RecipeInstallation, first_run.installation_id)
        assert installation is not None
        revision = session.get(CatalogDocumentRevision, installation.recipe_revision_id)
        assert revision is not None
        for index, native in enumerate(ordered_natives[1:], start=2):
            document = {**revision.document, "settings": native_settings[native]}
            native_revision = _clone(
                session,
                revision,
                revision_number=index,
                document=document,
                content_digest=document_sha256(document),
            )
            native_installation = _clone(
                session, installation, recipe_revision_id=native_revision.id
            )
            alias = f"public-{native.name.lower()}"
            aliases[native] = alias
            _clone(
                session,
                first_run,
                installation_id=native_installation.id,
                alias=alias,
            )
    for native in ordered_natives:
        assert recipe_key_routes(service.sessions, [aliases[native]]) == [
            *BASE_KEY_ROUTES,
            native,
        ]
    assert recipe_key_routes(
        service.sessions, [aliases[native] for native in ordered_natives]
    ) == [*BASE_KEY_ROUTES, *ordered_natives]


def test_route_publication_waits_for_key_grants_then_heals(
    tmp_path, postgres_engine, monkeypatch
):

    upstream = FakeLiteLlm()
    unavailable = True
    transactions = set()

    @event.listens_for(postgres_engine, "begin")
    def begin(connection):
        transactions.add(connection)

    @event.listens_for(postgres_engine, "commit")
    @event.listens_for(postgres_engine, "rollback")
    def end(connection):
        transactions.discard(connection)

    def handle(request):
        assert not transactions, "key HTTP must not hold a SQL transaction"
        if unavailable and request.url.path == "/key/update":
            return httpx2.Response(503)
        return upstream.handle(request)

    def activated(_content):
        assert upstream.keys["sweep"]["allowed_routes"] == [
            GatewayInferenceRoute.OPENAI,
            GatewayInferenceRoute.MODEL_INFO,
            GatewayInferenceRoute.AUDIO_VOICES,
            GatewayInferenceRoute.SYSTEMONE,
        ]
        return True

    service, _, applied, run_id = setup(
        tmp_path,
        engine=postgres_engine,
        validate=activated,
        settings={
            "kind": "decision",
            "context_tokens": {"value": 1024, "change_effect": "restart"},
        },
    )
    gateway = GatewayKeyService(
        master_key=lambda: MASTER,
        transport=httpx2.MockTransport(handle),
        intent_root=tmp_path / "key-mutations",
        route_grants=lambda models, runs: recipe_key_routes(
            service.sessions, models, include_run_ids=runs
        ),
    )
    assert isinstance(gateway.create("sweep"), GatewayKeyCreated)
    original = upstream.keys["sweep"]["key"]
    service._prepare_key_routes = gateway.prepare_recipe_routes
    with pytest.raises(UnknownOutcomeError):
        service.publish_run(run_id)
    assert not applied
    unavailable = False
    with service.sessions.begin() as session:
        _recipe_run(session, run_id).route_state = RouteState.PENDING

    reconcile = gateway.reconcile_route_grants

    async def api_restart():
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        observations = 0

        def observed():
            nonlocal observations
            observations += 1
            if observations == 1:
                raise SQLAlchemyError("injected database observation outage")
            result = reconcile()
            loop.call_soon_threadsafe(stop.set)
            return result

        monkeypatch.setattr(gateway, "reconcile_route_grants", observed)
        # New API scheduler, same durable intent. No worker has a gateway service.
        await asyncio.wait_for(
            _keep_recipe_routes(
                RecipeOperationWorker(service.sessions, service, clock=lambda: NOW),
                gateway,
                stop,
                interval_seconds=0.001,
            ),
            timeout=30,
        )
        assert observations == 2

    asyncio.run(api_restart())
    assert applied
    assert upstream.keys["sweep"]["key"] == original
    # Gateway drift after publication heals on an API tick after another restart.
    upstream.keys["sweep"]["allowed_routes"] = [
        GatewayInferenceRoute.OPENAI,
        GatewayInferenceRoute.MODEL_INFO,
        GatewayInferenceRoute.AUDIO_VOICES,
    ]
    asyncio.run(api_restart())
    assert upstream.keys["sweep"]["allowed_routes"] == [
        GatewayInferenceRoute.OPENAI,
        GatewayInferenceRoute.MODEL_INFO,
        GatewayInferenceRoute.AUDIO_VOICES,
        GatewayInferenceRoute.SYSTEMONE,
    ]
    assert upstream.keys["sweep"]["key"] == original


def test_worker_waits_for_api_publication_without_gateway_authority(tmp_path):

    service, _, applied, run_id = setup(tmp_path)
    with service.sessions.begin() as session:
        _recipe_run(session, run_id).route_state = RouteState.PENDING

    def prepare(runs):
        return require_existing_recipe_routes(service.sessions, runs)

    with pytest.raises(RecipeRouteNotReady):
        prepare(frozenset({run_id}))
    worker = RecipeOperationWorker(
        service.sessions, service, clock=lambda: NOW, reconcile_routes=False
    )
    worker.tick()
    worker.redrive_run(run_id)
    assert not applied
    # The API publishes; the worker can then retain it while withdrawing peers.
    service.publish_run(run_id)
    prepare(frozenset({run_id}))
    prepare(frozenset())

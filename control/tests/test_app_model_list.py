"""App discovery combines live Controller facts with the caller's LiteLLM view."""

import json
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import read_recipe, read_recipe_api

from vonk_agent_protocol.state_machines import RunState
from vonk_control.catalog.revision_contract import (
    rederive_projection,
    write_catalog_projection,
)
from vonk_control.gateway.app_model_list import install_app_model_list_routes
from vonk_control.gateway.external_contract import (
    ExternalDeploymentSpec,
    ExternalDestination,
)
from vonk_control.gateway.keys import GatewayKeyError
from vonk_control.model_primitives import Base
from vonk_control.models.catalog import CatalogDocument, CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun
from vonk_control.models.fleet import AgentNode
from vonk_control.models.gateway import GatewayExternalDeployment
from vonk_control.models.mapping import ClusterMapping
from vonk_control.stored.json_values import write_guard_mode

from .test_app_job_keys import _RecordingLiteLlm, _service
from .test_gateway_keys import _created

NOW = datetime(2026, 12, 27, tzinfo=UTC)
NODE = "spk_" + "a" * 32
MODELS = "/v1/models"
INFO = "/v1/model/info"
VOICES = "/v1/audio/voices"
NATIVE = {
    "conversation": "chat",
    "voice": "audio_speech",
    "vectors": "embedding",
    "objects": "detection",
    "live": "realtime",
}


def _seed(
    session: Session,
    alias: str,
    example: str,
    state: RunState,
    *,
    capabilities: list[str] | None = None,
) -> None:
    examples = files("vonk_forge_contracts").joinpath("examples")
    if example in {"audio-job", "mesh-job"}:
        raw = (
            examples.joinpath("recipe-job.json")
            .read_text()
            .replace("image-job", example)
        )
    else:
        raw = examples.joinpath(f"recipe-{example}.json").read_text()
    doc = json.loads(raw)
    doc["identity"]["slug"] = alias
    recipe = read_recipe(doc)
    projection = rederive_projection({}, recipe)
    if example in {"video-generation", "image-generation"}:
        api = read_recipe_api(
            json.loads(examples.joinpath(f"recipe-api-{example}.json").read_text())
        )
        projection = projection.model_copy(update={"api": api})
    if capabilities is not None:
        projection = projection.model_copy(update={"served_capabilities": capabilities})
    document = CatalogDocument(
        kind="recipe",
        publisher=recipe.identity.publisher,
        slug=alias,
        title=alias,
        created_by="test",
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(document)
    session.flush()
    revision = CatalogDocumentRevision(
        document_id=document.id,
        slug=alias,
        publisher=document.publisher,
        kind="recipe",
        revision_number=1,
        schema_version=2,
        state="active",
        document=doc,
        projected=write_catalog_projection(projection),
        content_digest=uuid4().hex * 2,
        created_by="test",
        created_at=NOW,
    )
    session.add(revision)
    session.flush()
    mapping = ClusterMapping(
        recipe_revision_id=revision.id,
        topology_name="single-node",
        generation=1,
        node_count=1,
        state="ready",
        parameters={},
        placement_digest=uuid4().hex * 2,
        endpoint_owner_node_id=NODE,
        created_by="test",
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(mapping)
    session.flush()
    installation = RecipeInstallation(
        recipe_revision_id=revision.id,
        mapping_id=mapping.id,
        mapping_generation=1,
        image_digest="sha256:" + "a" * 64,
        plan_digest="a" * 64,
        plan={},
        state="installed",
        actor="test",
        created_at=NOW,
        updated_at=NOW,
    )
    session.add(installation)
    with write_guard_mode(strict=False):
        session.flush()
    session.add(
        RecipeRun(
            installation_id=installation.id,
            mapping_id=mapping.id,
            mapping_generation=1,
            alias=alias,
            state=state,
            plan={},
            plan_digest="a" * 64,
            actor="test",
            created_at=NOW,
            updated_at=NOW,
        )
    )
    with write_guard_mode(strict=False):
        session.flush()


class _LiteLlm(_RecordingLiteLlm):
    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path not in {MODELS, INFO}:
            return super().handle(request)
        assert "cookie" not in request.headers
        secret = request.headers.get("api-key") or request.headers.get(
            "authorization", ""
        ).removeprefix("Bearer ")
        item = next(
            (item for item in self.keys.values() if item["key"] == secret), None
        )
        if item is None:
            return httpx.Response(
                401,
                json={"error": {"message": "Invalid key"}},
                headers={"www-authenticate": "Bearer"},
            )
        aliases = item["models"] or list(NATIVE)
        if request.url.path == INFO:
            allowed_routes = item.get("allowed_routes")
            if allowed_routes is not None and "model_info_routes" not in allowed_routes:
                return httpx.Response(
                    403,
                    json={"error": {"message": "Route not allowed"}},
                )
            aliases = [alias for alias in aliases if alias in NATIVE]
            rows = []
            for alias in aliases:
                info: dict[str, Any] = {"mode": NATIVE[alias]}
                if alias == "voice":
                    info["supported_endpoints"] = [
                        "/v1/audio/speech",
                        VOICES,
                    ]
                    info["vonk_audio_speech"] = {
                        "voices": ["alloy", "echo"],
                    }
                rows.append({"model_name": alias, "model_info": info})
            return httpx.Response(200, json={"data": rows})
        if request.url.params.get("client_version"):
            return httpx.Response(
                200, json={"models": [{"slug": alias} for alias in aliases]}
            )
        # LiteLLM can echo an explicitly allowlisted name even when it has no deployment.
        rows = [
            {
                "id": alias,
                "object": "model",
                "owned_by": "openai",
                **({"mode": NATIVE[alias]} if alias in NATIVE else {}),
            }
            for alias in aliases
        ]
        return httpx.Response(200, json={"object": "list", "data": rows})


@pytest.fixture
def scenario(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'model-list.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)
    with sessions.begin() as session:
        session.add(AgentNode(node_id=NODE, state="active"))
        session.flush()
        for alias, example, state in (
            ("make-video", "video-generation", RunState.RUNNING),
            ("make-image", "image-generation", RunState.RUNNING),
            ("stopped-video", "video-generation", RunState.STOPPED),
            ("starting-image", "image-generation", RunState.STARTING),
            ("no-api-facts", "job", RunState.RUNNING),
            ("make-music", "audio-job", RunState.RUNNING),
            ("make-mesh", "mesh-job", RunState.RUNNING),
        ):
            _seed(session, alias, example, state)
    fake = _LiteLlm()
    keys = _service(fake, tmp_path)
    app = FastAPI()
    install_app_model_list_routes(
        app,
        sessions=sessions,
        gateway_keys=keys,
        transport=httpx.MockTransport(fake.handle),
    )
    with TestClient(app) as client:
        yield client, keys, sessions
    engine.dispose()


def _rows(client: TestClient, path: str, headers: dict[str, str]) -> dict[str, Any]:
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    field = "id" if path == MODELS else "model_name"
    rows = response.json()["data"]
    result = {row[field]: row for row in rows}
    assert len(result) == len(rows)
    return result


def _modes(rows: dict[str, Any], path: str) -> dict[str, str]:
    return {
        alias: (row if path == MODELS else row["model_info"])["mode"]
        for alias, row in rows.items()
    }


@pytest.mark.parametrize("path", [MODELS, INFO])
def test_jobs_key_sees_only_running_video_and_image_facts(scenario, path: str) -> None:
    client, keys, sessions = scenario
    secret = _created(keys.create("app", jobs=True)).key
    headers = {"authorization": f"Bearer {secret}", "cookie": "session=controller"}
    rows = _rows(client, path, headers)
    assert _modes(rows, path) == {
        **NATIVE,
        "make-video": "video_generation",
        "make-image": "image_generation",
    }
    if path == INFO:
        assert rows["make-video"]["model_info"]["supported_endpoints"] == ["/v1/videos"]
        assert (
            "/v1/images/generations"
            in rows["make-image"]["model_info"]["supported_endpoints"]
        )
    # Repeat with the same (cached) key: only key identity is cached, never run state.
    with sessions.begin() as session:
        run = session.scalar(select(RecipeRun).where(RecipeRun.alias == "make-video"))
        assert run is not None
        run.state = RunState.STOPPED
    assert _modes(_rows(client, path, headers), path) == {
        **NATIVE,
        "make-image": "image_generation",
    }


@pytest.mark.parametrize("path", [MODELS, INFO])
@pytest.mark.parametrize("jobs", [False, True])
def test_allowlist_is_not_discovery_and_jobs_right_is_required(
    scenario, path: str, jobs: bool
) -> None:
    client, keys, _ = scenario
    secret = _created(
        keys.create(
            "scoped",
            jobs=jobs,
            models=[
                "voice",
                "make-image",
                "starting-image",
                "stopped-video",
                "no-api-facts",
                "make-music",
                "make-mesh",
            ],
        )
    ).key
    expected = {"voice": "audio_speech"}
    if jobs:
        expected["make-image"] = "image_generation"
    assert (
        _modes(_rows(client, path, {"authorization": f"Bearer {secret}"}), path)
        == expected
    )


@pytest.mark.parametrize("path", [MODELS, INFO])
def test_old_unrestricted_key_and_alternate_key_header_keep_native_list(
    scenario, path: str
) -> None:
    client, keys, _ = scenario
    old = _created(keys.create("old")).key
    app = _created(keys.create("app", jobs=True)).key
    assert (
        _modes(_rows(client, path, {"authorization": f"Bearer {old}"}), path) == NATIVE
    )
    assert _modes(_rows(client, path, {"api-key": old}), path) == NATIVE
    assert (
        _modes(
            _rows(client, path, {"api-key": old, "authorization": f"Bearer {app}"}),
            path,
        )
        == NATIVE
    )
    assert (
        _modes(_rows(client, path, {"authorization": f"Bearer {app}"}), path) != NATIVE
    )
    # An upstream refusal wins even when the jobs bearer has been cached.
    refused = client.get(
        path, headers={"api-key": "invalid", "authorization": f"Bearer {app}"}
    )
    assert refused.status_code == 401
    assert refused.headers["www-authenticate"] == "Bearer"
    assert refused.json() == {"error": {"message": "Invalid key"}}


def test_native_query_and_alternate_listing_shape_pass_through(scenario) -> None:
    client, keys, _ = scenario
    secret = _created(keys.create("app", jobs=True)).key
    response = client.get(
        f"{MODELS}?client_version=0.1", headers={"authorization": f"Bearer {secret}"}
    )
    assert response.status_code == 200
    assert response.json() == {"models": [{"slug": alias} for alias in NATIVE]}


def test_external_deployment_sharing_historical_job_alias_is_preserved(
    scenario,
) -> None:
    client, keys, sessions = scenario
    with sessions.begin() as session:
        session.add(
            GatewayExternalDeployment(
                alias="stopped-video",
                desired_revision=1,
                desired_spec=ExternalDeploymentSpec(
                    alias="stopped-video",
                    litellm_params={"model": "openai/external-video"},
                    destination=ExternalDestination(origins=["provider:openai"]),
                ),
                request_id=str(uuid4()),
                created_at=NOW,
                updated_at=NOW,
            )
        )
    secret = _created(
        keys.create("ext-viewer", jobs=False, models=["voice", "stopped-video"])
    ).key
    rows = _rows(client, MODELS, {"authorization": f"Bearer {secret}"})
    assert set(rows) == {"voice", "stopped-video"}


def test_audio_voices_are_served_from_published_model_info(scenario) -> None:
    client, keys, _ = scenario
    secret = _created(keys.create("tts")).key
    headers = {"authorization": f"Bearer {secret}"}
    response = client.get(VOICES, headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"object": "list", "voices": ["alloy", "echo"]}

    selected = client.get(f"{VOICES}?model=voice", headers=headers)
    assert selected.status_code == 200
    assert selected.json() == {"object": "list", "voices": ["alloy", "echo"]}
    assert (
        client.get(f"{VOICES}?model=conversation", headers=headers).status_code == 404
    )
    assert client.get(VOICES).status_code == 401
    assert client.get(VOICES, headers={"api-key": secret}).status_code == 200


def test_audio_voices_enforces_model_scope_and_passes_through_litellm_403(
    scenario, tmp_path: Path
) -> None:
    client, keys, _ = scenario
    scoped_secret = _created(keys.create("chat-only", models=["conversation"])).key
    scoped_headers = {"authorization": f"Bearer {scoped_secret}"}
    scoped = client.get(VOICES, headers=scoped_headers)
    assert scoped.status_code == 200
    assert scoped.json() == {"object": "list", "voices": []}
    assert (
        client.get(f"{VOICES}?model=voice", headers=scoped_headers).status_code == 404
    )

    fake = _LiteLlm()
    isolated_keys = _service(fake, tmp_path / "isolated")
    restricted = _created(isolated_keys.create("no-model-info"))
    for record in fake.keys.values():
        if record["key"] == restricted.key:
            record["allowed_routes"] = ["openai_routes"]
    app = FastAPI()
    install_app_model_list_routes(
        app,
        sessions=None,
        gateway_keys=isolated_keys,
        transport=httpx.MockTransport(fake.handle),
    )
    forbidden = TestClient(app).get(
        VOICES, headers={"authorization": f"Bearer {restricted.key}"}
    )
    assert forbidden.status_code == 403


@pytest.mark.parametrize("payload", [{}, [], {"data": "not-a-list"}])
def test_audio_voices_returns_502_on_malformed_upstream_listing(
    payload: object,
) -> None:
    app = FastAPI()
    install_app_model_list_routes(
        app,
        sessions=None,
        gateway_keys=None,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json=payload)
        ),
    )
    resp = TestClient(app).get(VOICES, headers={"authorization": "Bearer sk-any"})
    assert resp.status_code == 502
    assert resp.json() == {
        "error": {"message": "Inference gateway answer is unreadable"}
    }


def test_upstream_request_error_returns_502() -> None:
    def _boom(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("gateway down")

    app = FastAPI()
    install_app_model_list_routes(
        app,
        sessions=None,
        gateway_keys=None,
        transport=httpx.MockTransport(_boom),
    )
    resp = TestClient(app).get(MODELS, headers={"authorization": "Bearer sk-any"})
    assert resp.status_code == 502
    assert resp.json() == {"error": {"message": "Inference gateway unavailable"}}


def test_key_and_db_faults_fall_back_to_native_listing(
    scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, keys, _ = scenario
    secret = _created(keys.create("app", jobs=True)).key
    headers = {"authorization": f"Bearer {secret}"}

    def _key_err(_secret: str):
        raise GatewayKeyError("litellm key info unavailable")

    monkeypatch.setattr(keys, "verify_job_key", _key_err)
    assert _modes(_rows(client, MODELS, headers), MODELS) == NATIVE

    monkeypatch.undo()

    def _db_err(*_args, **_kwargs):
        raise OperationalError("SELECT 1", {}, Exception("db down"))

    monkeypatch.setattr("vonk_control.gateway.app_model_list._job_models", _db_err)
    assert _modes(_rows(client, MODELS, headers), MODELS) == NATIVE


@pytest.mark.parametrize("path", [MODELS, INFO])
def test_discovery_reports_the_role_for_a_job_model(scenario, path: str) -> None:
    client, keys, _ = scenario
    secret = _created(keys.create("app", jobs=True)).key
    rows = _rows(client, path, {"authorization": f"Bearer {secret}"})
    assert rows["make-video"]["role"] == "video"
    assert rows["make-image"]["role"] == "image"
    if path == INFO:
        assert rows["make-video"]["model_info"]["role"] == "video"
        assert rows["make-image"]["model_info"]["role"] == "image"


@pytest.mark.parametrize("path", [MODELS, INFO])
def test_discovery_reports_the_role_for_a_native_recipe_name(
    scenario, path: str
) -> None:
    client, keys, sessions = scenario
    # ``conversation`` is in the fake LiteLLM listing; save its run with both
    # chat and code roles so the alias role follows chat, not code.
    with sessions.begin() as session:
        _seed(
            session,
            "conversation",
            "source-build",
            RunState.RUNNING,
            capabilities=["code-generation", "chat"],
        )
    old = _created(keys.create("old")).key
    rows = _rows(client, path, {"authorization": f"Bearer {old}"})
    assert rows["conversation"]["role"] == "chat"
    if path == INFO:
        assert rows["conversation"]["model_info"]["role"] == "chat"

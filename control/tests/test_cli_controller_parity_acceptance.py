"""HTTP contract parity for the current operator API and CLI.

The server below is deliberately small, but it is a real FastAPI HTTP
boundary: request and response documents are validated against the checked-in
generated OpenAPI schema, and the same routes accept bearer or cookie+CSRF
authentication. This keeps CLI coverage connected to the wire contract
without rebuilding the retired service ledger in a test double.
"""

from __future__ import annotations

import json
import os
import re
from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from cluster_profiles import cli
from tests.token_support import TokenCodec
from vonk_control.fleet_profile_contract.definitions import (
    FleetProfileDefinition,
    FleetProfileInput,
)
from vonk_control.fleet_projection.common import FleetSnapshot
from vonk_control.library_projection.service import LibraryProjection
from vonk_control.models.catalog import CatalogDocumentHead, CatalogDocumentRevision
from vonk_control.observation.transfer import (
    OBSERVATION_MEDIA_TYPE,
    ObservationTransferResponse,
    observation_response,
)

from .observation_transfer_peer import observation_document
from .test_fleet_profiles_canonical import _seed, _sessions

ROOT = Path(__file__).resolve().parents[2]
schema_path = Path(
    os.environ.get(
        "VONK_OPERATOR_OPENAPI",
        str(ROOT / "src/cluster_profiles/schemas/control-openapi.json"),
    )
)
OPENAPI = json.loads(schema_path.read_text())
if "/api/model/library" not in OPENAPI.get("paths", {}):
    pytest.skip(
        "requires the current singular operator OpenAPI", allow_module_level=True
    )

TOKEN = "operator-test-token"
CSRF = "operator-test-csrf"
REQUEST_KEY = "00000000-0000-4000-8000-000000000099"
OPERATION_ID = "00000000-0000-4000-8000-000000000100"
PROFILE_ID = "00000000-0000-4000-8000-000000000101"
NOW = "2026-09-10T10:00:00+00:00"
SPARK = "spk_" + "1" * 32
RECIPE_SELECTOR = "vonk-forge/synthetic-tiny-build"


class ModelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_key: str


def _profile() -> dict[str, Any]:
    return {
        "id": PROFILE_ID,
        "number": 1,
        "revision": 1,
        "name": "Default",
        "description": "",
        "installation_policy": "keep-cached",
        "labels": {},
        "favorite": False,
        "assignments": [],
        "definition": FleetProfileDefinition().model_dump(mode="json"),
        "profile_digest": "a" * 64,
        "created_by": "operator",
        "created_at": NOW,
        "updated_at": NOW,
    }


def _model_operation(state: str = "succeeded") -> dict[str, Any]:
    phase = "completed" if state == "succeeded" else "copying"
    return {
        "action": "download",
        "selector": "qwen-code",
        "request_key": REQUEST_KEY,
        "state": state,
        "phase": phase,
        "progress": {
            "phase": phase,
            "completed_bytes": 128,
            "total_bytes": 128,
            "total_bytes_known": True,
        },
        "transferred_bytes": 128,
        "total_bytes": 128,
        "operation_id": OPERATION_ID,
    }


def _library(kind: str) -> dict[str, Any]:
    return {
        "generated_at": NOW,
        kind: [],
        "facets": {
            "usage": [],
            "family": [],
            "line": [],
            "version": [],
            "quantization": [],
        },
        "next_cursor": None,
        "filters": {},
        "freshness_policy": {},
    }


def _fleet() -> FleetSnapshot:
    return FleetSnapshot.model_validate_json(
        json.dumps(
            {
                "event_cursor": 0,
                "generated_at": NOW,
                "authority_revision": "a" * 64,
                "nodes": [
                    {
                        "id": SPARK,
                        "display_name": "Atlas",
                        "hostname": "atlas",
                        "lifecycle": "active",
                        "labels": {},
                        "connection": {
                            "agent_state": "active",
                            "certificate_state": "valid",
                            "online_state": "online",
                            "offline_reason": None,
                            "last_seen_at": NOW,
                            "last_seen_age_seconds": 0,
                        },
                        "inventory": None,
                        "telemetry": None,
                        "installed": [],
                        "loaded": [],
                        "reservations": {
                            "disk_bytes": 0,
                            "unified_memory_bytes": 0,
                            "host_memory_bytes": 0,
                            "gpu_memory_bytes": 0,
                            "port_count": 0,
                        },
                        "warnings": [],
                    }
                ],
            }
        )
    )


def _route_template(path: str) -> str:
    for pattern, template in (
        (
            r"^/api/model/operations/[^/]+/cancel$",
            "/api/model/operations/{operation_id}/cancel",
        ),
        (r"^/api/model/operations/[^/]+$", "/api/model/operations/{operation_id}"),
        (r"^/api/model/[^/]+/(download|remove)$", "/api/model/{selector}/\\1"),
        (
            r"^/api/profile/[0-9]+/(definition|load|preview|progress)$",
            "/api/profile/{number}/\\1",
        ),
        (r"^/api/profile/[0-9]+$", "/api/profile/{number}"),
    ):
        match = re.match(pattern, path)
        if match:
            return (
                template.replace("\\1", match.group(1)) if match.lastindex else template
            )
    return path


def _validator(schema: dict[str, object]) -> Draft202012Validator:
    # Component references are document-relative, so validate against the
    # schema embedded next to the OpenAPI components it points into.
    return Draft202012Validator({**schema, "components": OPENAPI["components"]})


def _validate_contract(path: str, method: str, status: int, payload: object) -> None:
    operation = OPENAPI["paths"][_route_template(path)][method.lower()]
    response = operation["responses"][str(status)]
    schema = response.get("content", {}).get("application/json", {}).get("schema")
    if schema is not None:
        _validator(schema).validate(payload)


def _validate_request(path: str, method: str, payload: object) -> None:
    if payload is None:
        return
    operation = OPENAPI["paths"][_route_template(path)][method.lower()]
    body = operation.get("requestBody", {})
    schema = body.get("content", {}).get("application/json", {}).get("schema")
    if schema is not None:
        _validator(schema).validate(payload)


def _auth(request: Request, *, mutation: bool = False) -> None:
    bearer = request.headers.get("authorization") == f"Bearer {TOKEN}"
    cookie = request.cookies.get("__Host-vonk_session") == TOKEN
    if not (bearer or cookie):
        raise HTTPException(status_code=401, detail="authentication required")
    if mutation and cookie and request.headers.get("x-csrf-token") != CSRF:
        raise HTTPException(status_code=403, detail="csrf required")


def _profile_application() -> dict[str, Any]:
    return {
        "id": OPERATION_ID,
        "request_key": REQUEST_KEY,
        "profile_id": PROFILE_ID,
        "profile_digest": "a" * 64,
        "plan_digest": "b" * 64,
        "state": "succeeded",
        "current_step": 1,
        "total_steps": 1,
        "current_operation_id": OPERATION_ID,
        "status_reason": None,
        "progress": {
            "intended_profile": {
                "profile_digest": "a" * 64,
                "reviewed_plan_digest": "c" * 64,
                "reviewed_application_id": OPERATION_ID,
                "installation_policy": "keep-cached",
                "scope": {"node_ids": [SPARK]},
                "assignments": [],
            }
        },
        "result": {"changed": True, "completed_steps": 1},
        "created_at": NOW,
        "updated_at": NOW,
    }


def _profile_preview(profile: dict[str, Any]) -> dict[str, Any]:
    """An allowed empty review; load submits its current plan digest."""
    return {
        "schema_version": 2,
        "profile_id": PROFILE_ID,
        "profile_name": profile["name"],
        "profile_digest": "a" * 64,
        "profile_revision": profile["revision"],
        "profile_definition": None,
        "allowed": True,
        "scope": {"node_ids": [SPARK], "idle_node_ids": []},
        "summary": {
            "already_correct": 0,
            "placements": 0,
            "builds": 0,
            "distributions": 0,
            "installs": 0,
            "starts": 0,
            "stops": 0,
            "uninstalls": 0,
            "blockers": 0,
        },
        "assignments": [],
        "resolved_assignments": [],
        "admission_decisions": [],
        "preparation_decisions": [],
        "effects": {"runs": [], "installations": [], "superseded": []},
        "steps": [],
        "reasons": [],
        "generated_at": NOW,
        "assessments": [],
        "preparations": [],
        "plan_digest": "c" * 64,
    }


def _app() -> FastAPI:

    app = FastAPI()
    profile = _profile()
    sessions = _sessions()
    _seed(sessions)
    with sessions.begin() as session:
        for revision in session.scalars(select(CatalogDocumentRevision)):
            session.add(
                CatalogDocumentHead(
                    kind=revision.kind,
                    publisher=revision.publisher,
                    slug=revision.slug,
                    active_revision_id=revision.id,
                )
            )
    library = LibraryProjection(
        sessions,
        cursors=TokenCodec(b"p" * 32).cursor_codec(),
        clock=lambda: datetime.fromisoformat(NOW),
    )

    @app.get("/api/model/library")
    def model_library(request: Request) -> dict[str, Any]:
        _auth(request)
        return _library("models")

    @app.get("/api/recipe/library")
    def recipe_library(request: Request) -> dict[str, Any]:
        _auth(request)
        return library.recipe_library().model_dump(mode="json")

    @app.get("/api/fleet")
    def fleet(request: Request) -> ObservationTransferResponse:
        _auth(request)
        return observation_response(_fleet(), resource="fleet")

    @app.post("/api/model/{selector}/download", status_code=202)
    def model_download(
        selector: str, body: ModelRequest, request: Request
    ) -> dict[str, Any]:
        _auth(request, mutation=True)
        return {
            **_model_operation(),
            "selector": selector,
            "request_key": body.request_key,
        }

    @app.get("/api/model/operations/{operation_id}")
    def model_operation(operation_id: str, request: Request) -> dict[str, Any]:
        _auth(request)
        return {**_model_operation(), "operation_id": operation_id}

    @app.get("/api/profile/{number}")
    def get_profile(number: int, request: Request) -> dict[str, Any]:
        _auth(request)
        if number != 1:
            raise HTTPException(status_code=404, detail="profile not found")
        return profile

    @app.put("/api/profile/{number}")
    def save_profile(
        number: int, body: FleetProfileInput, request: Request
    ) -> dict[str, Any]:
        _auth(request, mutation=True)
        if number != 1:
            raise HTTPException(status_code=404, detail="profile not found")
        profile["name"] = body.name
        profile["definition"] = body.model_dump(
            mode="json", exclude={"expected_revision"}
        )
        profile["assignments"] = [
            {
                "selector": item.recipe_selector.replace("/", "-"),
                "display_name": item.recipe_selector,
                "recipe_selector": item.recipe_selector,
                "spark_ids": list(item.spark_ids),
                "assigned_sparks": len(item.spark_ids),
                "model": {"state": "Not loaded"},
                "recipe": {
                    "selector": item.recipe_selector,
                    "state": "Not loaded",
                },
            }
            for item in body.assignments
        ]
        return profile

    @app.get("/api/profile/{number}/definition")
    def get_definition(number: int, request: Request) -> dict[str, Any]:
        _auth(request)
        if number != 1:
            raise HTTPException(status_code=404, detail="profile not found")
        return {key: profile[key] for key in ("id", "number", "revision", "definition")}

    @app.post("/api/profile/{number}/preview")
    def preview_profile(number: int, request: Request) -> dict[str, Any]:
        _auth(request, mutation=True)
        if number != 1:
            raise HTTPException(status_code=404, detail="profile not found")
        return _profile_preview(profile)

    @app.post("/api/profile/{number}/load", status_code=202)
    def load_profile(number: int, request: Request) -> dict[str, Any]:
        _auth(request, mutation=True)
        if number != 1:
            raise HTTPException(status_code=404, detail="profile not found")
        return _profile_application()

    @app.get("/api/profile/{number}/progress")
    def profile_progress(number: int, request: Request) -> dict[str, Any]:
        _auth(request)
        if number != 1:
            raise HTTPException(status_code=404, detail="profile not found")
        return _profile_application()

    return app


class HTTPTransport:
    request_timeout_seconds = 15.0

    def __init__(self, client: TestClient, *, browser: bool = False) -> None:
        self.client = client
        self.browser = browser

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, object] | None = None,
        *,
        extra_headers: dict[str, str] | None = None,
        query: dict[str, str] | None = None,
        timeout_seconds: float | None = None,
        retry: bool = True,
        parse: object = None,
    ) -> dict[str, object]:
        _validate_request(path, method, payload)
        headers = dict(extra_headers or {})
        if method.upper() == "GET" and path == "/api/fleet":
            headers["accept"] = OBSERVATION_MEDIA_TYPE
        if self.browser:
            headers["x-csrf-token"] = CSRF
            self.client.cookies.set("__Host-vonk_session", TOKEN)
        else:
            headers["authorization"] = f"Bearer {TOKEN}"
        response = self.client.request(
            method, path, headers=headers, json=payload, params=query
        )
        if response.status_code >= 400:
            raise AssertionError(response.text)
        if method.upper() == "GET" and path == "/api/fleet":
            return observation_document(response)
        value = response.json() if response.content else {}
        _validate_contract(path, method, response.status_code, value)
        return value


def _cli(transport: HTTPTransport, *argv: str) -> dict[str, object]:
    output = StringIO()
    with redirect_stdout(output):
        code = cli.main(
            argv,
            control_client=transport,
            request_id_factory=lambda: REQUEST_KEY,
        )
    assert code == 0, output.getvalue()
    document = json.loads(output.getvalue())
    # The CLI prints the API document plus its client-contract version.
    document.pop("schema_version", None)
    return document


def test_bearer_cli_and_cookie_csrf_operator_outputs_match() -> None:
    app = _app()
    cli_transport = HTTPTransport(TestClient(app))
    # The browser carries its session cookie on its own client, as a browser does.
    browser_transport = HTTPTransport(TestClient(app), browser=True)

    assert _cli(
        cli_transport, "model", "library", "--json"
    ) == browser_transport.request("GET", "/api/model/library")
    assert _cli(
        cli_transport, "recipe", "library", "--json"
    ) == browser_transport.request("GET", "/api/recipe/library")
    assert _cli(
        cli_transport, "--profile", "1", "profile", "--json"
    ) == browser_transport.request("GET", "/api/profile/1")

    assert _cli(cli_transport, "fleet", "--json") == browser_transport.request(
        "GET", "/api/fleet"
    )

    request: dict[str, object] = {"request_key": REQUEST_KEY}
    assert _cli(
        cli_transport, "model", "download", "qwen-code", "--json"
    ) == browser_transport.request("POST", "/api/model/qwen-code/download", request)

    assignment = {
        "recipe_selector": RECIPE_SELECTOR,
        "spark_ids": [SPARK],
        "desired_state": "running",
    }
    profile_body = {
        "name": "Default",
        "assignments": [assignment],
        "expected_revision": 1,
    }
    assert _cli(
        cli_transport,
        "--profile",
        "1",
        "profile",
        "add",
        RECIPE_SELECTOR,
        "--spark",
        SPARK,
        "--json",
    ) == browser_transport.request("PUT", "/api/profile/1", profile_body)

    load_request: dict[str, object] = {
        "request_key": REQUEST_KEY,
    }
    assert _cli(
        cli_transport,
        "--profile",
        "1",
        "profile",
        "load",
        "--yes",
        "--json",
    ) == browser_transport.request("POST", "/api/profile/1/load", load_request)
    assert _cli(
        cli_transport, "--profile", "1", "profile", "progress", "--json"
    ) == browser_transport.request("GET", "/api/profile/1/progress")

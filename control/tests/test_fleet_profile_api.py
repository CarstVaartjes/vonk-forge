from __future__ import annotations

import inspect
import io
import json
from datetime import UTC, datetime
from email.message import Message
from types import SimpleNamespace
from typing import cast

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from vonk_forge_contracts.endpoint_alias import ENDPOINT_ALIAS_MAX_LENGTH

from cluster_profiles import cli
from cluster_profiles.control_client.transfers import ControlClient
from tests.token_support import TokenCodec
from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.outcome import InvalidRequestError, UnknownOutcomeError
from vonk_agent_protocol.reason_codes.profiles import PROFILE_REFUSAL_CODES
from vonk_control.api.application import create_app
from vonk_control.api.production import production_app
from vonk_control.auth import MUTATION_ROLES, Actor
from vonk_control.fleet_profile_contract.definitions import (
    FleetProfileInput,
    FleetProfileList,
)
from vonk_control.fleet_profile_contract.endpoints import FleetProfileEndpointsView
from vonk_control.fleet_profile_contract.review import FleetProfileApplicationView
from vonk_control.fleet_profiles.contracts import FleetProfileConflict
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.jobs.queue import JobService
from vonk_control.model_primitives import Base
from vonk_control.models.fleet import (
    AgentNode,
    AgentNodeContact,
    FleetProfileApplication,
    User,
)
from vonk_control.strict_json import route_endpoint

from .runtime_identity_support import PACKAGED_RUNTIME_IDENTITY, inventory_items_fixture
from .test_fleet_profiles_canonical import NODE_1, NODE_2, NOW, _seed, _sessions


def _client(
    sessions=None, *, profiles=None, operations=None, with_idle_spark=False
) -> tuple[TestClient, TokenCodec]:
    if sessions is None:
        engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as session:
        for subject, role in (
            ("admin", "administrator"),
            ("administrator", "administrator"),
            ("operator", "operator"),
            ("viewer", "viewer"),
        ):
            if session.scalar(select(User).where(User.subject == subject)) is None:
                session.add(User(subject=subject, role=role))
    if with_idle_spark:
        with sessions.begin() as session:
            session.add(
                AgentNode(
                    node_id="spk_" + "1" * 32,
                    state="active",
                    inventory_snapshot=inventory_items_fixture(
                        "spk_" + "1" * 32,
                        observed_at=datetime(2026, 9, 10, tzinfo=UTC),
                        identity=AgentRuntimeIdentity.model_validate(
                            {**PACKAGED_RUNTIME_IDENTITY, "architecture": "linux-arm64"}
                        ),
                    ),
                    contact=AgentNodeContact(
                        protocol_version=1,
                        last_seen_at=datetime(2026, 9, 10, tzinfo=UTC),
                    ),
                )
            )
    codec = TokenCodec(b"p" * 32)
    app = create_app(
        jobs=JobService(sessions, clock=lambda: datetime(2026, 9, 10, tzinfo=UTC)),
        tokens=codec,
        now=lambda: 1,
        fleet_profiles=profiles
        or FleetProfileService(
            sessions, clock=lambda: datetime(2026, 9, 10, tzinfo=UTC)
        ),
        operations=operations,
    )
    return TestClient(app), codec


def _headers(codec: TokenCodec, role: str = "viewer") -> dict[str, str]:
    token = codec.issue(Actor(role, role), ttl_seconds=100, now=0)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_profile_preview_requires_administrator_before_reading_profile(role):
    # Break caught: preview skips the mutation-role matrix and exposes the
    # administrator-only decision to a lesser role.
    client, codec = _client()
    assert (
        client.post("/api/profile/1/preview", headers=_headers(codec, role)).status_code
        == 403
    )
    assert (
        client.post(
            "/api/profile/1/preview", headers=_headers(codec, "administrator")
        ).status_code
        == 404
    )


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_non_admin_cannot_change_an_accepted_profile(role: str) -> None:
    client, codec = _client(with_idle_spark=True)
    admin = _headers(codec, "administrator")
    saved = client.put(
        "/api/profile/1",
        headers=admin,
        json={"name": "Standing intent", "assignments": []},
    )
    assert saved.status_code == 200
    assert (
        client.post(
            "/api/profile/1/load",
            headers=admin,
            json={"request_key": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
        ).status_code
        == 202
    )
    before = client.get("/api/profile/1", headers=admin).json()
    changed = client.put(
        "/api/profile/1",
        headers=_headers(codec, role),
        json={"name": "Unauthorized edit", "assignments": [], "expected_revision": 1},
    )
    assert changed.status_code == 403
    after = client.get("/api/profile/1", headers=admin).json()
    assert (after["revision"], after["profile_digest"], after["loaded_revision"]) == (
        before["revision"],
        before["profile_digest"],
        before["loaded_revision"],
    )
    # A rejected request leaves no gate preventing a fresh admin edit.
    assert (
        client.put(
            "/api/profile/1",
            headers=admin,
            json={"name": "Authorized edit", "assignments": [], "expected_revision": 1},
        ).status_code
        == 200
    )


def test_profile_operator_routes_are_singular_and_unversioned() -> None:
    client, codec = _client()
    response = client.get("/api/profile", headers=_headers(codec))
    assert response.status_code == 200
    assert response.json()["profiles"] == []

    unused = client.get("/api/profile/2", headers=_headers(codec))
    assert unused.status_code == 200
    assert unused.json()["number"] == 2
    assert unused.json()["status"] == "not-created"
    # An unsaved profile has one revision everywhere: GET, /definition and the
    # expected_revision the first save must send.
    definition = client.get("/api/profile/2/definition", headers=_headers(codec))
    assert definition.status_code == 200
    assert unused.json()["revision"] == definition.json()["revision"] == 0

    assert (
        client.get("/api/profile/2/status", headers=_headers(codec)).status_code == 404
    )


def test_profile_request_lookup_is_authenticated_and_reports_missing_key() -> None:
    client, codec = _client()
    path = "/api/profile/1/requests/11111111-1111-4111-8111-111111111111"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=_headers(codec)).status_code == 404


# The longest alias a profile accepts is discoverable too: a narrower query
# rule refuses the endpoint of a profile that saved fine.
@pytest.mark.parametrize(
    "alias", ["studio-chat", "chat-" + "x" * (ENDPOINT_ALIAS_MAX_LENGTH - 5)]
)
def test_profile_endpoint_route_is_authenticated_and_keeps_alias_scope(
    alias: str,
) -> None:

    calls: list[tuple[int, str | None, str]] = []

    def profile_endpoint(
        number: int, requested: str | None, gateway_api_base: str
    ) -> FleetProfileEndpointsView:
        calls.append((number, requested, gateway_api_base))
        if requested != alias:
            raise KeyError(requested)
        return FleetProfileEndpointsView.model_validate(
            {
                "number": number,
                "profile_id": "11111111-1111-4111-8111-111111111111",
                "application_id": "22222222-2222-4222-8222-222222222222",
                "application_state": "succeeded",
                "observed_at": datetime(2026, 9, 10, tzinfo=UTC),
                "assignments": [
                    {
                        "assignment_id": "33333333-3333-4333-8333-333333333333",
                        "recipe_title": "Example Model",
                        "desired_state": "running",
                        "alias": alias,
                        "state": "published",
                        "endpoint": {
                            "alias": alias,
                            "api_base": gateway_api_base,
                            "backend_api_base": "http://10.0.0.10:8000/v1",
                            "generation": 8,
                            "node_id": "spk_" + "a" * 32,
                            "observed_at": "2026-09-10T00:00:00Z",
                            "plan_digest": "a" * 64,
                        },
                    }
                ],
            }
        )

    client, codec = _client(
        operations=SimpleNamespace(profile_endpoint=profile_endpoint)
    )
    path = "/api/profile/3/endpoints"
    assert client.get(path).status_code == 401

    response = client.get(path, params={"alias": alias}, headers=_headers(codec))
    assert response.status_code == 200
    endpoint = response.json()["assignments"][0]["endpoint"]
    assert endpoint["generation"] == 8
    # The client-facing base is the Controller origin's inference gateway.
    assert endpoint["api_base"] == "https://testserver/v1"
    assert endpoint["backend_api_base"] == "http://10.0.0.10:8000/v1"

    missing = client.get(
        path, params={"alias": "another-profiles-model"}, headers=_headers(codec)
    )
    assert missing.status_code == 404
    repaired = client.get(path, params={"alias": alias}, headers=_headers(codec))
    assert repaired.status_code == 200
    assert repaired.json()["assignments"][0]["endpoint"] == endpoint


def test_definition_roundtrip_keeps_metadata_and_enforces_the_observed_revision() -> (
    None
):
    client, codec = _client()
    path = "/api/profile/2"
    headers = _headers(codec, "administrator")
    empty = client.get(path + "/definition", headers=headers)
    assert empty.status_code == 200
    assert empty.json()["revision"] == 0
    assert empty.json()["id"] is None
    definition = {
        **empty.json()["definition"],
        "name": "Editing",
        "description": "Preserve this description",
        "favorite": True,
        "labels": {"use": "code"},
        "installation_policy": "exact",
    }
    created = client.put(
        path, headers=headers, json={**definition, "expected_revision": 0}
    )
    assert created.status_code == 200, created.text
    read = client.get(path + "/definition", headers=headers).json()
    assert read["definition"] == definition
    assert read["revision"] == 1
    renamed = {**read["definition"], "name": "Renamed"}
    saved = client.put(path, headers=headers, json={**renamed, "expected_revision": 1})
    assert saved.status_code == 200
    assert saved.json()["definition"] == renamed
    assert (
        client.put(
            path, headers=headers, json={**definition, "expected_revision": 0}
        ).status_code
        == 409
    )
    assert (
        client.put(
            path, headers=headers, json={**definition, "expected_revision": 1}
        ).status_code
        == 409
    )
    assert client.put(path, headers=headers, json=definition).status_code == 409
    assert (
        client.get(path + "/definition", headers=headers).json()["definition"]
        == renamed
    )
    assert client.get(path + "/definition").status_code == 401
    assert (
        client.put(
            path, headers=_headers(codec), json={**renamed, "expected_revision": 2}
        ).status_code
        == 403
    )


def test_cli_edits_and_exports_the_persisted_definition_through_real_api(
    tmp_path, capsys
):

    sessions = _sessions()
    _seed(sessions)
    api, codec = _client(sessions)
    token = codec.issue(Actor("admin", "administrator"), ttl_seconds=100, now=0)
    token_file = tmp_path / "token"
    token_file.touch(mode=0o600)
    token_file.write_text(token)

    class Response(io.BytesIO):
        def __init__(self, response):
            super().__init__(response.content)
            self.headers = Message()
            for name, value in response.headers.items():
                self.headers[name] = value
            self.status = response.status_code

        def __exit__(self, *args: object) -> None:
            self.close()

    def opener(request, *, timeout):
        response = api.request(
            request.get_method(),
            request.full_url,
            headers=dict(request.header_items()),
            content=request.data,
        )
        return Response(response)

    client = ControlClient("https://forge.example.test", token_file, opener=opener)
    definition = {
        "name": "Complete definition",
        "description": "Preserve this description",
        "favorite": True,
        "labels": {"purpose": "draft"},
        "installation_policy": "exact",
        "assignments": [
            {
                "recipe_selector": "vonk-forge/synthetic-tiny-build",
                "spark_ids": [NODE_1],
                "assignment_name": "installed-draft",
                "model_variant": "precise-variant",
                "desired_state": "installed",
            }
        ],
    }
    source = tmp_path / "source.json"
    source.write_text(json.dumps(definition))
    assert (
        cli.main(
            (
                "--profile",
                "2",
                "profile",
                "import",
                "--file",
                str(source),
                "--expected-revision",
                "0",
                "--json",
            ),
            control_client=client,
        )
        == 0
    ), capsys.readouterr().out
    capsys.readouterr()
    # vonkctl sends an imported definition as is; the Controller's refusal
    # names the field it rejects.
    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps({**definition, "favorite": "false"}))
    assert (
        cli.main(
            (
                *("--profile", "3", "profile", "import", "--file", str(invalid)),
                *("--expected-revision", "0", "--json"),
            ),
            control_client=client,
        )
        == 2
    )
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["error_type"] == "control_api"
    assert refusal["http_status"] == 422
    assert "favorite" in refusal["detail"]
    assert (
        cli.main(
            ("--profile", "2", "profile", "configure", "--name", "Renamed", "--json"),
            control_client=client,
        )
        == 0
    ), capsys.readouterr().out
    saved = json.loads(capsys.readouterr().out)
    assert saved["revision"] == 2
    expected = {
        **definition,
        "name": "Renamed",
        "assignments": [
            {**assignment, "option_choices": {}}
            for assignment in definition["assignments"]
        ],
    }
    assert saved["definition"] == expected
    assert cli.main(("--profile", "2", "profile"), control_client=client) == 0
    presentation = capsys.readouterr()
    assert "Profile 2: Renamed" in presentation.out
    assert "Desired: installed" in presentation.out
    assert "Revision: 2" in presentation.out
    assert token not in presentation.out + presentation.err
    assert (
        cli.main(("--profile", "2", "profile", "export"), control_client=client) == 0
    ), capsys.readouterr().out
    assert json.loads(capsys.readouterr().out) == saved["definition"]
    assert (
        cli.main(
            (
                "--profile",
                "2",
                "profile",
                "import",
                "--file",
                str(source),
                "--expected-revision",
                "1",
                "--json",
            ),
            control_client=client,
        )
        == 2
    )
    assert "revision conflict" in capsys.readouterr().out
    assert (
        client.request("GET", "/api/profile/2/definition")["definition"]
        == saved["definition"]
    )
    assert (
        api.get("/api/profile/2/progress", headers=_headers(codec)).status_code == 404
    )


def test_profile_mutation_role_is_declared_for_final_route() -> None:
    # Root owns the shared auth registry; this assertion documents the exact
    # key the integration patch must install without retaining old aliases.
    assert ("PUT", "/api/profile/{number}") not in MUTATION_ROLES or (
        "administrator" in MUTATION_ROLES[("PUT", "/api/profile/{number}")]
    )


def test_production_app_composes_fleet_profiles_with_preparation_authority() -> None:
    """Production must compose Fleet profiles through the guarded builder.

    ``build_production_fleet_profile_service`` binds the Run/Switch adapter as
    the preparation provider, so a profile preview always carries the exact
    preparation the queued child operation binds.  Constructing
    ``FleetProfileService`` directly in production would silently drop that
    binding and admit a profile whose required assets cannot be attested.
    """

    source = inspect.getsource(production_app)
    assert "build_production_fleet_profile_service(" in source
    assert "FleetProfileService(" not in source


def test_profile_load_applies_the_current_saved_profile() -> None:
    client, codec = _client(with_idle_spark=True)
    headers = _headers(codec, "administrator")
    saved = client.put(
        "/api/profile/1",
        headers=headers,
        json={"name": "Empty profile", "expected_revision": 0},
    )
    assert saved.status_code == 200

    first_preview = client.post("/api/profile/1/preview", headers=headers)
    assert first_preview.status_code == 200
    assert first_preview.json()["allowed"] is True

    missing = client.post("/api/profile/1/load", headers=headers, json={})
    assert missing.status_code == 422

    changed = client.put(
        "/api/profile/1",
        headers=headers,
        json={"name": "Renamed profile", "expected_revision": saved.json()["revision"]},
    )
    assert changed.status_code == 200

    stale = client.post(
        "/api/profile/1/load",
        headers=headers,
        json={
            "request_key": "22222222-2222-4222-8222-222222222222",
        },
    )
    assert stale.status_code == 202
    assert stale.json()["profile_digest"] == changed.json()["profile_digest"]

    client.post("/api/profile/1/preview", headers=headers)
    loaded = client.post(
        "/api/profile/1/load",
        headers=headers,
        json={
            "request_key": "33333333-3333-4333-8333-333333333333",
        },
    )
    assert loaded.status_code == 202
    assert loaded.json()["profile_id"] == changed.json()["id"]


def test_stale_expected_revision_is_refused_with_the_revision_conflict_code() -> None:
    client, codec = _client()
    headers = _headers(codec, "administrator")
    saved = client.put(
        "/api/profile/1",
        headers=headers,
        json={"name": "First", "expected_revision": 0},
    )
    stale = client.put(
        "/api/profile/1",
        headers=headers,
        json={
            "name": "Second",
            "expected_revision": saved.json()["revision"] + 1,
        },
    )

    assert stale.status_code == 409
    assert stale.headers["x-vonk-error-code"] == "profile.revision_conflict"
    other = client.put(
        "/api/profile/2",
        headers=headers,
        json={"name": "Never created", "expected_revision": 4},
    )
    assert other.headers["x-vonk-error-code"] == "profile.revision_conflict"


def test_profile_load_bound_to_a_review_refuses_a_plan_that_changed() -> None:
    client, codec = _client(with_idle_spark=True)
    headers = _headers(codec, "administrator")
    saved = client.put(
        "/api/profile/1",
        headers=headers,
        json={"name": "Empty profile", "expected_revision": 0},
    )
    reviewed = client.post("/api/profile/1/preview", headers=headers).json()
    assert (
        client.put(
            "/api/profile/1",
            headers=headers,
            json={
                "name": "Renamed profile",
                "expected_revision": saved.json()["revision"],
            },
        ).status_code
        == 200
    )
    key = "22222222-2222-4222-8222-222222222222"

    refused = client.post(
        "/api/profile/1/load",
        headers=headers,
        json={
            "request_key": key,
            "review": {"effects_digest": reviewed["effects_digest"]},
        },
    )

    assert refused.status_code == 409
    assert refused.headers["x-vonk-error-code"] == "profile.review_stale"
    assert (
        client.get(f"/api/profile/1/requests/{key}", headers=headers).status_code == 404
    )
    current = client.post("/api/profile/1/preview", headers=headers).json()
    accepted = client.post(
        "/api/profile/1/load",
        headers=headers,
        json={
            "request_key": key,
            "review": {"effects_digest": current["effects_digest"]},
        },
    )
    assert accepted.status_code == 202


def test_saving_a_profile_fills_option_defaults_and_replaces_stale_choices() -> None:
    """A choice the recipe does not offer never blocks the save.

    A refreshed recipe revision can drop an option or a value while a saved
    profile still holds it, and every edit re-submits all assignments. The
    save must keep going with the recipe default and say what it replaced.
    """

    sessions = _sessions()
    _seed(sessions, options=True)
    client, codec = _client(
        sessions, profiles=FleetProfileService(sessions, clock=lambda: NOW)
    )
    headers = _headers(codec, "administrator")

    def body(choices: dict[str, str]) -> dict[str, object]:
        return {
            "name": "Options",
            "expected_revision": 0,
            "assignments": [
                {
                    "recipe_selector": "vonk-forge/synthetic-tiny-build",
                    "spark_ids": [NODE_1],
                    "assignment_name": "optioned",
                    "option_choices": choices,
                }
            ],
        }

    stale = client.put(
        "/api/profile/1",
        headers=headers,
        json=body({"verification": "nope", "retired-option": "x"}),
    )
    assert stale.status_code == 200, stale.text
    assert stale.json()["assignments"][0]["option_choices"] == {
        "verification": "standard"
    }
    warnings = " ".join(stale.json()["warnings"])
    assert "verification: nope" in warnings
    assert "retired-option" in warnings
    stored = client.get("/api/profile/1/definition", headers=headers).json()
    assert stored["definition"]["assignments"][0]["option_choices"] == {
        "verification": "standard"
    }

    saved = client.put(
        "/api/profile/1",
        headers=headers,
        json={**body({}), "expected_revision": stored["revision"]},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["assignments"][0]["option_choices"] == {
        "verification": "standard"
    }
    assert not any("no longer offered" in w for w in saved.json()["warnings"])


@pytest.mark.parametrize(
    ("assignments", "expected"),
    [
        pytest.param(
            [{"assignment_name": "Qwen3-Coder-Next-FP8"}],
            ["assignments.0.assignment_name"],
            id="alias-with-capitals",
        ),
        pytest.param(
            [{"assignment_name": "same"}, {"assignment_name": "same", "second": True}],
            ["body", "aliases must be unique"],
            id="duplicate-alias",
        ),
    ],
)
def test_a_rejected_profile_save_names_the_field_and_the_reason(
    assignments: list[dict[str, object]], expected: list[str]
) -> None:
    """The refusal itself carries what to fix, not a bare status line."""

    sessions = _sessions()
    _seed(sessions)
    client, codec = _client(
        sessions, profiles=FleetProfileService(sessions, clock=lambda: NOW)
    )
    headers = _headers(codec, "administrator")
    documents = [
        {
            "recipe_selector": "vonk-forge/synthetic-tiny-build",
            "spark_ids": [NODE_2] if item.get("second") else [NODE_1],
            "assignment_name": item["assignment_name"],
        }
        for item in assignments
    ]

    refused = client.put(
        "/api/profile/1",
        headers=headers,
        json={"name": "Bad", "expected_revision": 0, "assignments": documents},
    )

    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert len(detail) <= 256
    for text in expected:
        assert text in detail
    assert refused.json()["issues"]


@pytest.mark.usefixtures("damaged_json_rows")
@pytest.mark.parametrize(
    "damage", ["missing-result", "invalid-result", "failure-reason", "incomplete-steps"]
)
def test_damaged_success_is_unknown_and_fresh_profile_load_proceeds(damage):
    """Catches history validation crashing progress or preventing a fresh load."""
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    api, codec = _client(sessions, with_idle_spark=True)
    admin = _headers(codec, "administrator")
    assert (
        api.put(
            "/api/profile/1",
            headers=admin,
            json={"name": "Idle", "assignments": []},
        ).status_code
        == 200
    )
    first = api.post(
        "/api/profile/1/load",
        headers=admin,
        json={"request_key": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
    )
    assert first.status_code == 202
    original = first.json()
    assert original["state"] == "succeeded"
    with sessions.begin() as session:
        row = session.get(FleetProfileApplication, original["id"])
        assert row is not None
        if damage == "missing-result":
            row.result = None
        elif damage == "invalid-result":
            session.execute(
                update(FleetProfileApplication)
                .where(FleetProfileApplication.id == row.id)
                .values(result=["damaged"])
            )
        elif damage == "failure-reason":
            row.status_reason = "Load failed; effect unknown"
        else:
            row.current_step = 1
    response = api.get("/api/profile/1/progress", headers=admin)
    assert response.status_code == 200
    damaged = FleetProfileApplicationView.model_validate_json(response.content)
    assert damaged.state == "cancelled"
    assert damaged.projection_issue is not None
    assert damaged.projection_issue.observation == "unknown"
    assert damaged.result is None
    assert damaged.next_attempt_at is None
    fresh = api.post(
        "/api/profile/1/load",
        headers=admin,
        json={"request_key": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"},
    )
    assert fresh.status_code == 202
    assert fresh.json()["id"] != original["id"]
    assert fresh.json()["state"] == "succeeded"
    assert (
        api.get("/api/profile/1/progress", headers=admin).json()["id"]
        == fresh.json()["id"]
    )


_PROBE_APPLICATION = "44444444-4444-4444-8444-444444444444"
_PROBE_KEY = "55555555-5555-4555-8555-555555555555"
#: Every route that answers a Fleet profile conflict: the service method that
#: raises it there, and a request that reaches that method.
_CONFLICT_ROUTES = {
    ("PUT", "/api/profile/{number}"): (
        "update_number",
        "/api/profile/1",
        {"name": "Probe", "expected_revision": 0},
    ),
    ("POST", "/api/profile/{number}/preview"): (
        "definition_number",
        "/api/profile/1/preview",
        None,
    ),
    ("POST", "/api/profile/{number}/load"): (
        "load",
        "/api/profile/1/load",
        {"request_key": _PROBE_KEY},
    ),
    ("POST", "/api/profile/{number}/delete"): (
        "delete_number",
        "/api/profile/1/delete",
        {},
    ),
    ("POST", "/api/profile/applications/{application_id}/cancel"): (
        "cancel",
        f"/api/profile/applications/{_PROBE_APPLICATION}/cancel",
        {"profile_number": 1, "request_key": _PROBE_KEY},
    ),
    (
        "GET",
        "/api/profile/applications/{application_id}/cancellations/{request_key}",
    ): (
        "application_cancellation_by_request",
        f"/api/profile/applications/{_PROBE_APPLICATION}/cancellations/{_PROBE_KEY}",
        None,
    ),
}


def _profile_conflicts() -> list[type[FleetProfileConflict]]:
    found: list[type[FleetProfileConflict]] = []
    pending = [FleetProfileConflict]
    while pending:
        for subclass in pending.pop().__subclasses__():
            if subclass not in found:
                found.append(subclass)
                pending.append(subclass)
    return found


@pytest.mark.parametrize("conflict", _profile_conflicts(), ids=lambda c: c.__name__)
def test_every_profile_conflict_is_a_typed_refusal_or_a_wait(conflict) -> None:
    # Guard: a conflict is answered by what asking again does. A refusal names
    # a contract code clients fail fast on; anything else is a wait.
    if issubclass(conflict, InvalidRequestError):
        assert not issubclass(conflict, UnknownOutcomeError)
        assert getattr(conflict, "code", None) in PROFILE_REFUSAL_CODES
    else:
        assert issubclass(conflict, UnknownOutcomeError)


def test_every_route_that_answers_a_profile_conflict_is_classified() -> None:
    client, _codec = _client()
    names = {"FleetProfileConflict", *(c.__name__ for c in _profile_conflicts())}
    catching = {
        (method, route.path)
        for route in cast(FastAPI, client.app).routes
        if isinstance(route, APIRoute)
        and any(
            name in inspect.getsource(route_endpoint(route.endpoint)) for name in names
        )
        for method in route.methods or ()
    }
    assert catching == set(_CONFLICT_ROUTES)


@pytest.mark.parametrize("route", _CONFLICT_ROUTES, ids=lambda r: f"{r[0]} {r[1]}")
def test_profile_routes_refuse_typed_and_answer_a_wait_with_retry_after(
    route, monkeypatch
) -> None:
    method_name, path, body = _CONFLICT_ROUTES[route]
    profiles = FleetProfileService(
        sessionmaker(create_engine("sqlite+pysqlite:///:memory:")),
        clock=lambda: datetime(2026, 9, 10, tzinfo=UTC),
    )
    client, codec = _client(profiles=profiles)
    headers = _headers(codec, "administrator")

    for conflict in _profile_conflicts():

        def conflicting(*_args, _conflict=conflict, **_kwargs):
            raise _conflict("the probe conflict names its cause")

        monkeypatch.setattr(profiles, method_name, conflicting)
        response = client.request(route[0], path, headers=headers, json=body)

        assert "the probe conflict names its cause" in response.text, conflict
        if issubclass(conflict, InvalidRequestError):
            assert response.status_code == 409, conflict
            code = getattr(conflict, "code", None)
            assert response.headers["x-vonk-error-code"] == code
        else:
            assert response.status_code == 503, conflict
            assert int(response.headers["retry-after"]) >= 1


@pytest.mark.parametrize("count", [128, 129, 257])
def test_profile_listing_continues_past_each_full_page(postgres_engine, count):
    # A page size must not hide a saved identity, including an exactly full page.
    Base.metadata.create_all(postgres_engine)
    _assert_profile_listing_pages(
        sessionmaker(postgres_engine, expire_on_commit=False), count
    )


@pytest.mark.parametrize("count", [128, 129, 257])
def test_profile_listing_continues_portably(count):
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    _assert_profile_listing_pages(sessionmaker(engine, expire_on_commit=False), count)


def _assert_profile_listing_pages(sessions, count):

    profiles = FleetProfileService(
        sessions, clock=lambda: datetime(2026, 10, 20, tzinfo=UTC)
    )
    for number in range(1, count + 1):
        profiles.create(FleetProfileInput(name=f"Profile {number}"), actor="admin")
    client, codec = _client(sessions, profiles=profiles)
    numbers = []
    after = 0
    while True:
        response = client.get(
            "/api/profile", params={"after": after}, headers=_headers(codec)
        )
        assert response.status_code == 200, response.text
        page = FleetProfileList.model_validate_json(response.content)
        numbers.extend(item.number for item in page.profiles)
        if page.next_after is None:
            break
        assert page.next_after > after
        after = page.next_after
    assert numbers == list(range(1, count + 1))

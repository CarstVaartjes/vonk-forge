"""The real load route and CLI preserve one reviewed, authorized application."""

from __future__ import annotations

import io
import json
import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from datetime import timedelta
from email.message import Message
from urllib.error import URLError
from uuid import uuid4

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import sessionmaker
from vonk_forge_contracts import RecipeDefinition, document_sha256

from cluster_profiles import cli
from cluster_profiles.control_client.transfers import ControlClient
from cluster_profiles.controller_cli.profile_load import (
    _review_and_submit_profile_load,
)
from vonk_agent_protocol.claims import AgentRuntimeIdentity
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.auth import Actor
from vonk_control.fleet_profile_contract.definitions import FleetProfileInput
from vonk_control.fleet_profile_contract.review import FleetProfileApplicationView
from vonk_control.fleet_profile_contract.switch_state import FleetProfileSwitchQueueItem
from vonk_control.fleet_profiles.contracts import FleetProfileAdmissionBusy
from vonk_control.fleet_profiles.factory import build_production_fleet_profile_service
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.lifecycle.types import State as LifecycleState
from vonk_control.model_primitives import Base
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import (
    InstallationNode,
    RecipeInstallation,
    RecipeRun,
    ResourceReservation,
)
from vonk_control.models.fleet import (
    AgentNode,
    AgentNodeContact,
    FleetProfile,
    FleetProfileApplication,
    FleetProfileSelection,
    User,
)
from vonk_control.models.jobs import Job
from vonk_control.models.operations import AgentOperation
from vonk_control.node_capacity import bump_node_capacity, read_node_capacity_versions
from vonk_control.run_switch_operations.service import RunSwitchOperationService

from .consumer_outcomes import not_adopted
from .display_fixtures import reworded
from .fleet_profiles_support import _exact_cleanup_profile, _SwitchAdapter
from .insert_collision_support import Rendezvous
from .lock_wait_support import backend_pid, lock_waits_behind
from .recipe_operations_support import started_recipe
from .runtime_identity_support import PACKAGED_RUNTIME_IDENTITY, inventory_items_fixture
from .test_fleet_profile_api import _client, _headers
from .test_fleet_profile_review import _replace_run
from .test_fleet_profiles_canonical import NOW, _seed


def _profile_api(engine):
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    _seed(sessions)
    api, codec = _client(sessions)
    headers = _headers(codec, "administrator")
    response = api.put(
        "/api/profile/1",
        headers=headers,
        json={"name": "Reviewed idle", "expected_revision": 0},
    )
    assert response.status_code == 200, response.text
    preview = api.post("/api/profile/1/preview", headers=headers)
    assert preview.status_code == 200, preview.text
    return sessions, api, codec, headers, preview.json()


def test_load_precondition_and_original_replay_use_current_authority(postgres_engine):
    sessions, api, codec, headers, preview = _profile_api(postgres_engine)
    path = "/api/profile/1/load"
    key = str(uuid4())
    body = {"request_key": key}
    for missing in (
        {},
        {"plan_digest": preview["plan_digest"]},
        {**body, "dry_run": True},
        {**body, "review": {}},
        {**body, "review": {"effects_digest": None}},
    ):
        assert api.post(path, headers=headers, json=missing).status_code == 422
    accepted = api.post(path, headers=headers, json=body)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["request_key"] == key
    with sessions() as session:
        selection = session.get(FleetProfileSelection, 1)
        assert selection is not None
        assert selection.application_id == accepted.json()["id"]
    changed = api.put(
        "/api/profile/1",
        headers=headers,
        json={"name": "Later edit", "expected_revision": 1},
    )
    assert changed.status_code == 200
    assert api.post(path, headers=headers, json=body).json() == accepted.json()
    # The latest request leads: a fresh load applies the current saved profile.
    latest = api.post(path, headers=headers, json={**body, "request_key": str(uuid4())})
    assert latest.status_code == 202, latest.text
    assert latest.json()["id"] != accepted.json()["id"]
    # A replay under the same key is the original accepted application.
    replay = api.post(path, headers=headers, json=body)
    assert replay.json()["id"] == accepted.json()["id"]
    assert (
        api.post(path, headers=_headers(codec, "operator"), json=body).status_code
        == 403
    )
    other_headers = {
        "Authorization": "Bearer "
        + codec.issue(Actor("admin", "administrator"), ttl_seconds=100, now=0)
    }
    other_actor_conflict = api.post(path, headers=other_headers, json=body)
    assert other_actor_conflict.status_code == 409, other_actor_conflict.text
    lookup = f"/api/profile/1/requests/{key}"
    assert api.get(lookup, headers=_headers(codec, "operator")).status_code == 404
    assert api.get(lookup, headers=headers).json() == accepted.json()
    with sessions.begin() as session:
        user = session.scalar(select(User).where(User.subject == "administrator"))
        assert user is not None
        user.role = "viewer"
    # The still-valid administrator token cannot override a current downgrade.
    assert api.post(path, headers=headers, json=body).status_code == 403
    assert api.get(lookup, headers=headers).status_code == 200
    with sessions.begin() as session:
        user = session.scalar(select(User).where(User.subject == "administrator"))
        assert user is not None
        user.disabled_at = NOW
    assert api.post(path, headers=headers, json=body).status_code == 403
    assert api.get(lookup, headers=headers).status_code == 403
    with sessions() as session:
        assert set(session.scalars(select(FleetProfileApplication.id))) == {
            accepted.json()["id"],
            latest.json()["id"],
        }


def test_draft_preview_over_http_is_the_review_of_the_save(postgres_engine):
    sessions, api, _codec, headers, saved = _profile_api(postgres_engine)
    path = "/api/profile/{}/preview"
    assert (
        api.post(path.format(1), headers=headers).json()["effects_digest"]
        == (saved["effects_digest"])
    )
    same = api.post(
        path.format(1),
        headers=headers,
        json={"definition": {"name": "Reviewed idle"}},
    )
    assert same.status_code == 200, same.text
    assert same.json()["effects_digest"] == saved["effects_digest"]
    assert same.json()["profile_revision"] is None
    # A profile that does not exist yet is previewed, never created.
    draft = api.post(
        path.format(2), headers=headers, json={"definition": {"name": "Second"}}
    )
    assert draft.status_code == 200, draft.text
    with sessions() as session:
        assert session.scalar(select(func.count(FleetProfile.id))) == 1
    assert api.post(path.format(2), headers=headers).status_code == 404
    api.put(
        "/api/profile/2",
        headers=headers,
        json={"name": "Second", "expected_revision": 0},
    )
    after = api.post(path.format(2), headers=headers)
    assert after.json()["effects_digest"] == draft.json()["effects_digest"]
    for bad in ({"definition": {"name": ""}}, {"definition": {"nope": 1}}, {}):
        assert api.post(path.format(2), headers=headers, json=bad).status_code == 422


def test_revoked_actor_cannot_submit_new_load(postgres_engine):
    sessions, api, codec, headers, _preview = _profile_api(postgres_engine)
    with sessions.begin() as session:
        author = session.scalar(select(User).where(User.subject == "administrator"))
        assert author is not None
        author.role = "viewer"
    response = api.post(
        "/api/profile/1/load", headers=headers, json={"request_key": str(uuid4())}
    )
    assert response.status_code == 403, response.text
    with sessions() as session:
        assert session.scalar(select(FleetProfileApplication)) is None
        assert session.get(FleetProfileSelection, 1) is None
    # Refusal leaves no receipt or gate blocking a current administrator.
    current_admin = {
        "Authorization": "Bearer "
        + codec.issue(Actor("admin", "administrator"), ttl_seconds=100, now=0)
    }
    fresh = api.post(
        "/api/profile/1/load",
        headers=current_admin,
        json={"request_key": str(uuid4())},
    )
    assert fresh.status_code == 202, fresh.text


def test_accepted_profile_roster_maintenance_survives_actor_revocation(postgres_engine):
    sessions, _api, _codec, _headers_unused, _preview = _profile_api(postgres_engine)
    profiles = FleetProfileService(
        sessions, clock=lambda: NOW, switch_adapter=_SwitchAdapter()
    )
    api, codec = _client(sessions, profiles=profiles)
    accepted = api.post(
        "/api/profile/1/load",
        headers=_headers(codec, "administrator"),
        json={"request_key": str(uuid4())},
    )
    assert accepted.status_code == 202, accepted.text
    with sessions.begin() as session:
        selection = session.get(FleetProfileSelection, 1)
        assert selection is not None
        generation = selection.generation
        author = session.scalar(select(User).where(User.subject == "administrator"))
        assert author is not None
        author.role = "viewer"
        session.add(
            AgentNode(
                node_id="spk_" + "3" * 32,
                state="active",
                inventory_snapshot=inventory_items_fixture(
                    "spk_" + "3" * 32,
                    observed_at=NOW,
                    identity=AgentRuntimeIdentity.model_validate(
                        {**PACKAGED_RUNTIME_IDENTITY, "architecture": "linux-arm64"}
                    ),
                ),
                contact=AgentNodeContact(protocol_version=2, last_seen_at=NOW),
            )
        )
    # The worker maintains the accepted snapshot without a new user decision.
    assert profiles.tick()
    with sessions() as session:
        selection = session.get(FleetProfileSelection, 1)
        assert selection is not None
        assert selection.generation == generation + 1
        assert selection.application_id != accepted.json()["id"]
        maintained = session.get(FleetProfileApplication, selection.application_id)
        assert maintained is not None
        assert maintained.actor == "administrator"
        assert maintained.progress["admission_pending"] is False


def test_cli_recovers_committed_load_after_lost_response_and_profile_edit(
    postgres_engine, tmp_path, capsys
):
    sessions, api, _codec, headers, _preview = _profile_api(postgres_engine)
    token = tmp_path / "token"
    token.touch(mode=0o600)
    token.write_text(headers["Authorization"].removeprefix("Bearer "))
    calls = []
    accepted = None

    class Response(io.BytesIO):
        def __init__(self, response):
            super().__init__(response.content)
            self.status = response.status_code
            self.headers = Message()
            for name, value in response.headers.items():
                self.headers[name] = value

        def __exit__(self, *args: object) -> None:
            self.close()

    def opener(request, *, timeout):
        nonlocal accepted
        method = request.get_method()
        calls.append(
            (
                method,
                request.full_url,
                json.loads(request.data) if request.data else None,
            )
        )
        response = api.request(
            method,
            request.full_url,
            headers=dict(request.header_items()),
            content=request.data,
        )
        if method == "POST":
            assert response.status_code == 202, response.text
            accepted = response.json()
            assert (
                api.put(
                    "/api/profile/1",
                    headers=headers,
                    json={"name": "Edited after acceptance", "expected_revision": 1},
                ).status_code
                == 200
            )
            raise URLError("connection lost after acceptance")
        return Response(response)

    key = str(uuid4())
    client = ControlClient("https://forge.example.test", token, opener=opener)
    code = cli.main(
        (
            "--profile",
            "1",
            "profile",
            "load",
            "--yes",
            "--request-key",
            key,
            "--json",
        ),
        control_client=client,
    )
    captured = capsys.readouterr()
    assert code == 0, captured.out
    printed = json.loads(captured.out)
    assert printed.pop("schema_version") == 3
    assert printed == accepted
    assert [method for method, _, _ in calls] == ["POST", "GET"]
    assert calls[0][2] == {
        "request_key": key,
    }
    assert calls[1][1].endswith(f"/api/profile/1/requests/{key}")
    with sessions() as session:
        assert len(list(session.scalars(select(FleetProfileApplication)))) == 1


def test_load_retries_a_transient_admission_owner(postgres_engine, monkeypatch) -> None:
    sessions, _api, _codec, _headers_unused, _preview = _profile_api(postgres_engine)
    now = [NOW]

    def clock():
        return now[0]

    planner = RunSwitchOperationService(sessions, clock=clock)
    profiles = build_production_fleet_profile_service(
        sessions, clock=clock, run_switch_operations=planner
    )
    api, codec = _client(sessions, profiles=profiles)
    headers = _headers(codec, "administrator")
    original = FleetProfileService._queue_application
    attempts = 0

    def busy_then_queue(service, reviewed, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise FleetProfileAdmissionBusy("transient admission owner")
        return original(service, reviewed, **kwargs)

    monkeypatch.setattr(FleetProfileService, "_queue_application", busy_then_queue)
    key = str(uuid4())
    response = api.post(
        "/api/profile/1/load", headers=headers, json={"request_key": key}
    )

    assert response.status_code == 202, response.text
    assert attempts == 1, "HTTP acceptance tries admission once without waiting"
    application_id = response.json()["id"]
    with sessions() as session:
        accepted = session.get(FleetProfileApplication, application_id)
        assert accepted is not None
        assert accepted.request_key == key
        accepted_plan = canonical_message(accepted.plan)
        intended = profiles.application(application_id).progress.intended_profile
        assert intended is not None
        accepted_intent = canonical_message(intended)
        accepted_ordinal = accepted.progress["workload_intent_ordinal"]
    profiles.tick()
    assert attempts == 2
    waiting = profiles.application(application_id)
    assert waiting.state == "queued"
    assert waiting.next_attempt_at is not None
    profiles.tick()
    assert attempts == 2, "a durable retry must not run before its due time"
    now[0] = waiting.next_attempt_at
    profiles.tick()
    assert attempts == 3
    lookup = api.get(f"/api/profile/1/requests/{key}", headers=headers)
    assert lookup.status_code == 200
    assert lookup.json()["id"] == application_id
    replay = api.post("/api/profile/1/load", headers=headers, json={"request_key": key})
    assert replay.status_code == 202
    assert replay.json()["id"] == application_id
    assert attempts == 3, "same-key replay observes the existing accepted owner"
    with sessions() as session:
        assert tuple(session.scalars(select(FleetProfileApplication.id))) == (
            application_id,
        )
        accepted = session.get(FleetProfileApplication, application_id)
        assert accepted is not None
        assert accepted.request_key == key
        assert canonical_message(accepted.plan) == accepted_plan
        assert (
            canonical_message(
                profiles.application(application_id).progress.intended_profile
            )
            == accepted_intent
        )
        assert accepted.progress["workload_intent_ordinal"] == accepted_ordinal
        selected = session.get(FleetProfileSelection, 1)
        assert selected is not None
        assert selected.application_id == application_id


@pytest.mark.parametrize("change", ["roster", "authority", "profile"])
def test_admission_change_preserves_consent_and_supersedes_a_newer_save(
    postgres_engine,
    monkeypatch,
    change,
):
    sessions, api, _codec, headers, _preview = _profile_api(postgres_engine)
    original = FleetProfileService._queue_application
    owner: FleetProfileService | None = None

    def after_preview(service, reviewed, **kwargs):
        nonlocal owner
        owner = service
        with sessions.begin() as session:
            if change == "roster":
                session.add(
                    AgentNode(
                        node_id="spk_" + "3" * 32,
                        state="active",
                        inventory_snapshot=inventory_items_fixture(
                            "spk_" + "3" * 32,
                            observed_at=NOW,
                            identity=AgentRuntimeIdentity.model_validate(
                                {
                                    **PACKAGED_RUNTIME_IDENTITY,
                                    "architecture": "linux-arm64",
                                }
                            ),
                        ),
                        contact=AgentNodeContact(protocol_version=2, last_seen_at=NOW),
                    )
                )
            elif change == "authority":
                user = session.scalar(
                    select(User).where(User.subject == "administrator")
                )
                assert user is not None
                user.role = "viewer"
            else:
                profile = session.scalar(select(FleetProfile))
                assert profile is not None
                profile.name = "Changed before admission"
                profile.revision += 1
        return original(service, reviewed, **kwargs)

    monkeypatch.setattr(FleetProfileService, "_queue_application", after_preview)
    response = api.post(
        "/api/profile/1/load",
        headers=headers,
        json={
            "request_key": str(uuid4()),
        },
    )
    assert (
        response.status_code
        == {"authority": 403, "roster": 202, "profile": 202}[change]
    ), response.text
    if change != "authority":
        assert owner is not None
        accepted = FleetProfileApplicationView.model_validate_json(response.content)
        monkeypatch.setattr(FleetProfileService, "_queue_application", original)
        owner._switch_adapter = _SwitchAdapter()
        for _ in range(3):
            waiting = owner.application(accepted.id)
            if not waiting.progress.admission_pending:
                break
            due = waiting.next_attempt_at
            assert due is not None
            owner._clock = lambda due=due: due
            assert owner.tick()
        ended = owner.application(accepted.id)
        assert ended.state == (
            LifecycleState.SUPERSEDED
            if change == "profile"
            else LifecycleState.SUCCEEDED
        )
        if change == "roster":
            assert ended.progress.intended_profile is not None
            assert "spk_" + "3" * 32 in ended.progress.intended_profile.scope.node_ids
    with sessions() as session:
        assert (session.scalar(select(FleetProfileApplication)) is None) == (
            change == "authority"
        )
        selection = session.get(FleetProfileSelection, 1)
        assert (selection is not None) == (change == "roster")


def test_concurrent_duplicate_reconciles_acceptance_before_reporting_stale_review(
    postgres_engine, monkeypatch
):
    sessions, api, _codec, headers, _preview = _profile_api(postgres_engine)
    rendezvous = Rendezvous(2)
    first_committed = threading.Event()
    second_request = ContextVar("second_request", default=False)
    original = FleetProfileService.preview
    body = {"request_key": str(uuid4())}

    def preview_after_lookup(service, *args, **kwargs):
        rendezvous.wait()
        if second_request.get():
            assert first_committed.wait(timeout=30)
        return original(service, *args, **kwargs)

    monkeypatch.setattr(FleetProfileService, "preview", preview_after_lookup)

    def submit(second):
        # Context follows the request into Starlette's worker thread.
        second_request.set(second)
        response = api.post("/api/profile/1/load", headers=headers, json=body)
        if not second:
            assert response.status_code == 202, response.text
            assert (
                api.put(
                    "/api/profile/1",
                    headers=headers,
                    json={
                        "name": "Edited after first acceptance",
                        "expected_revision": 1,
                    },
                ).status_code
                == 200
            )
            first_committed.set()
        return response

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(submit, second) for second in (False, True)]
        responses = [future.result(timeout=10) for future in futures]
    assert [response.status_code for response in responses] == [202, 202]
    assert responses[0].json() == responses[1].json()
    with sessions() as session:
        assert len(list(session.scalars(select(FleetProfileApplication)))) == 1


def test_admission_serializes_insertion_of_a_previously_unknown_spark(postgres_engine):
    sessions, api, _codec, headers, _preview = _profile_api(postgres_engine)
    snapshot_locked = threading.Event()
    release = threading.Event()

    def after_roster_read(
        _connection, _cursor, statement, _parameters, _context, _many
    ):
        # L11: admission reads active node rows plainly (no row lock).
        if (
            statement.startswith("SELECT agent_nodes.")
            and "WHERE agent_nodes.revoked_at IS NULL" in statement
        ):
            snapshot_locked.set()
            assert release.wait(timeout=30)

    def add_node():
        with sessions.begin() as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            session.add(
                AgentNode(
                    node_id="spk_" + "3" * 32,
                    state="active",
                    inventory_snapshot=inventory_items_fixture(
                        "spk_" + "3" * 32,
                        observed_at=NOW,
                        identity=AgentRuntimeIdentity.model_validate(
                            {**PACKAGED_RUNTIME_IDENTITY, "architecture": "linux-arm64"}
                        ),
                    ),
                    contact=AgentNodeContact(protocol_version=2, last_seen_at=NOW),
                )
            )

    event.listen(postgres_engine, "after_cursor_execute", after_roster_read)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                api.post,
                "/api/profile/1/load",
                headers=headers,
                json={
                    "request_key": str(uuid4()),
                },
            )
            try:
                assert snapshot_locked.wait(timeout=30)
                # A row lock on the two known Sparks cannot block an unrelated
                # enrollment. The final roster recheck parks the stale plan
                # for a fresh review instead of executing it or returning 409.
                add_node()
            finally:
                release.set()
            response = future.result(timeout=30)
        assert response.status_code == 202, response.text
        accepted = FleetProfileApplicationView.model_validate_json(response.content)
        assert accepted.progress.admission_pending
        with sessions() as session:
            assert session.scalar(select(FleetProfileApplication.id)) == accepted.id
    finally:
        release.set()
        event.remove(postgres_engine, "after_cursor_execute", after_roster_read)


@pytest.mark.parametrize("roster_changed", [False, True])
def test_recipe_head_changed_during_admission_is_followed_within_reviewed_scope(
    postgres_engine, monkeypatch, roster_changed: bool
):
    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    _seed(sessions)
    service = FleetProfileService(
        sessions, clock=lambda: NOW, switch_adapter=_SwitchAdapter()
    )
    api, codec = _client(sessions, profiles=service)
    headers = _headers(codec, "administrator")
    created = api.put(
        "/api/profile/1",
        headers=headers,
        json={
            "name": "Exact recipe",
            "expected_revision": 0,
            "assignments": [
                {
                    "recipe_selector": "vonk-forge/synthetic-tiny-build",
                    "spark_ids": ["spk_" + "1" * 32],
                    "desired_state": "running",
                }
            ],
        },
    )
    assert created.status_code == 200, created.text
    preview = api.post("/api/profile/1/preview", headers=headers).json()
    assert preview["allowed"]
    original = FleetProfileService._queue_application
    changed_revision_id = str(uuid4())

    def change_head(owner, reviewed, **kwargs):
        with sessions.begin() as session:
            previous = session.get(
                CatalogDocumentRevision,
                preview["resolved_assignments"][0]["recipe_revision_id"],
            )
            assert previous is not None
            document = RecipeDefinition.model_validate_json(
                json.dumps(previous.document)
            )
            document = reworded(document, "Updated recipe head")
            session.add(
                CatalogDocumentRevision(
                    id=changed_revision_id,
                    document_id=previous.document_id,
                    kind="recipe",
                    publisher=previous.publisher,
                    slug=previous.slug,
                    revision_number=2,
                    schema_version=2,
                    state="active",
                    document=document.model_dump(mode="json"),
                    content_digest=document_sha256(document.model_dump(mode="json")),
                    execution_key="d" * 64,
                    created_by="test",
                    created_at=NOW,
                )
            )
        return original(owner, reviewed, **kwargs)

    monkeypatch.setattr(FleetProfileService, "_queue_application", change_head)
    response = api.post(
        "/api/profile/1/load",
        headers=headers,
        json={
            "request_key": str(uuid4()),
        },
    )
    assert response.status_code == 202, response.text
    accepted = FleetProfileApplicationView.model_validate_json(response.content)
    assert accepted.progress.admission_pending
    assert accepted.progress.intended_profile is not None
    assert (
        accepted.progress.intended_profile.assignments[0].recipe_revision_id
        != changed_revision_id
    )
    monkeypatch.setattr(FleetProfileService, "_queue_application", original)
    removed_node_id: str | None = None
    if roster_changed:
        with sessions.begin() as session:
            # Revoke an idle member: the assigned Spark is still available,
            # but the load's reviewed whole-fleet membership changed.
            idle = session.get(AgentNode, preview["scope"]["idle_node_ids"][0])
            assert idle is not None
            removed_node_id = idle.node_id
            idle.revoked_at = service._clock()
    assert service.tick()
    followed = service.application(accepted.id)
    assert followed.progress.intended_profile is not None
    if roster_changed:
        assert removed_node_id is not None
        assert removed_node_id not in followed.progress.intended_profile.scope.node_ids
    assert (
        followed.progress.intended_profile.assignments[0].recipe_revision_id
        == changed_revision_id
    )
    with sessions() as session:
        assert list(session.scalars(select(FleetProfileApplication.id))) == [
            accepted.id
        ]


def _running_profile_api(tmp_path, engine):
    sessions, lifecycle, _adapter, service, profile, installed, nodes = (
        _exact_cleanup_profile(tmp_path, engine=engine)
    )
    run = started_recipe(
        sessions,
        lifecycle,
        installed.owner_id,
        nodes,
        request_id=str(uuid4()),
        alias="reviewed-endpoint",
    )
    api, codec = _client(sessions, profiles=service)
    headers = _headers(codec, "administrator")
    preview = api.post(f"/api/profile/{profile.number}/preview", headers=headers)
    assert preview.status_code == 200, preview.text
    assert preview.json()["allowed"], preview.text
    return sessions, api, headers, profile, installed, run, preview.json()


def _stopping_profile_api(tmp_path, engine):
    """The shape of `_profile_api` for a profile whose load stops a serving workload.

    A load that stops nothing needs no consent, so tests of consent and of the
    reviewed plan changing under the operator use a plan that does stop one.
    """

    sessions, api, headers, _profile, _installed, _run, preview = _running_profile_api(
        tmp_path, engine
    )
    return sessions, api, None, headers, preview


@pytest.mark.parametrize("change", ["run", "installation", "pending-job"])
def test_workload_change_during_admission_rejects_only_unreviewed_destructive_targets(
    tmp_path, postgres_engine, monkeypatch, change
):
    sessions, api, headers, profile, installed, run, _preview = _running_profile_api(
        tmp_path, postgres_engine
    )
    original_queue = FleetProfileService._queue_application
    replacement = None

    def change_effect(service, reviewed, **kwargs):
        nonlocal replacement
        if change == "run":
            replacement = _replace_run(sessions, run.owner_id)
        else:
            replacement = str(uuid4())
            with sessions.begin() as session:
                if change == "installation":
                    original = session.get(RecipeInstallation, installed.owner_id)
                    assert original is not None
                    session.add(
                        RecipeInstallation(
                            **{
                                column.name: getattr(original, column.name)
                                for column in RecipeInstallation.__table__.columns
                                if column.name != "id"
                            },
                            id=replacement,
                        )
                    )
                    for member in session.scalars(
                        select(InstallationNode).where(
                            InstallationNode.installation_id == installed.owner_id
                        )
                    ):
                        session.add(
                            InstallationNode(
                                **{
                                    column.name: getattr(member, column.name)
                                    for column in InstallationNode.__table__.columns
                                    if column.name not in {"id", "installation_id"}
                                },
                                id=str(uuid4()),
                                installation_id=replacement,
                            )
                        )
                else:
                    original = session.get(Job, run.id)
                    assert original is not None
                    session.add(
                        Job(
                            **{
                                column.name: getattr(original, column.name)
                                for column in Job.__table__.columns
                                if column.name not in {"id", "request_id", "state"}
                                and column.computed is None
                            },
                            id=replacement,
                            request_id=str(uuid4()),
                            state="queued",
                        )
                    )
        return original_queue(service, reviewed, **kwargs)

    monkeypatch.setattr(FleetProfileService, "_queue_application", change_effect)
    response = api.post(
        f"/api/profile/{profile.number}/load",
        headers=headers,
        json={
            "request_key": str(uuid4()),
        },
    )
    assert response.status_code == (202 if change == "pending-job" else 409), (
        response.text
    )
    with sessions() as session:
        assert (session.scalar(select(FleetProfileApplication)) is None) == (
            change != "pending-job"
        )
        model, expected = {
            "run": (RecipeRun, "running"),
            "installation": (RecipeInstallation, "installed"),
            "pending-job": (Job, "queued"),
        }[change]
        changed = session.get(model, replacement)
        assert changed is not None
        assert changed.state == expected


def test_admission_serializes_run_replacement_until_acceptance_commits(
    tmp_path, postgres_engine
):
    sessions, api, headers, profile, _installed, run, _preview = _running_profile_api(
        tmp_path, postgres_engine
    )
    snapshot_locked = threading.Event()
    release = threading.Event()

    def after_roster_read(
        _connection, _cursor, statement, _parameters, _context, _many
    ):
        # L10/L11: admission reads active node rows plainly without locking RecipeRun.
        if (
            statement.startswith("SELECT agent_nodes.")
            and "WHERE agent_nodes.revoked_at IS NULL" in statement
        ):
            snapshot_locked.set()
            assert release.wait(timeout=30)

    def change_run():
        with sessions.begin() as session:
            session.execute(text("SET LOCAL lock_timeout = '100ms'"))
            row = session.get(RecipeRun, run.owner_id)
            assert row is not None
            row.alias = "changed-after-review"

    event.listen(postgres_engine, "after_cursor_execute", after_roster_read)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                api.post,
                f"/api/profile/{profile.number}/load",
                headers=headers,
                json={
                    "request_key": str(uuid4()),
                },
            )
            try:
                assert snapshot_locked.wait(timeout=30)
                # Under L10, admission does not hold a row lock on RecipeRun.
                change_run()
            finally:
                release.set()
            response = future.result(timeout=30)
        assert response.status_code == 202, response.text
    finally:
        release.set()
        event.remove(postgres_engine, "after_cursor_execute", after_roster_read)


def test_first_dispatch_cannot_adopt_a_replacement_run_after_acceptance(
    tmp_path, postgres_engine
):
    sessions, _lifecycle, _adapter, service, profile, installed, nodes = (
        _exact_cleanup_profile(tmp_path, engine=postgres_engine)
    )
    # Start through the same production lifecycle used by the reviewed stop.
    run = started_recipe(
        sessions,
        _lifecycle,
        installed.owner_id,
        nodes,
        request_id=str(uuid4()),
        alias="reviewed-endpoint",
    )
    accepted = service.apply(
        profile.id,
        request_key=str(uuid4()),
        actor="admin",
    )
    replacement_id = _replace_run(sessions, run.owner_id)
    with sessions() as session:
        before_jobs = set(session.scalars(select(Job.id)))
    assert service.tick()
    observed = service.application(accepted.id)
    # An unmatched observation retains serving work and retries exact intent;
    # it does not authorize an unreviewed stop or claim a newer operator intent.
    assert observed.state == LifecycleState.RUNNING, observed
    assert observed.request_key == accepted.request_key
    assert observed.current_operation_id is None
    assert observed.next_attempt_at is not None
    now = service._clock() + timedelta(hours=2)
    service._clock = lambda: now
    for _ in range(32):
        service.tick()
        now += timedelta(seconds=30)
    # However long it waits, no timer ends it: it keeps waiting with its reason.
    waiting = service.application(accepted.id)
    assert waiting.state == LifecycleState.RUNNING, waiting.status_reason
    assert waiting.progress.cancellation is None
    assert waiting.next_attempt_at is not None
    with sessions() as session:
        replacement = session.get(RecipeRun, replacement_id)
        assert replacement is not None
        assert replacement.state == LifecycleState.RUNNING
        assert set(session.scalars(select(Job.id))) == before_jobs
    fresh = service.apply(profile.id, request_key=str(uuid4()), actor="admin")
    assert fresh.id != accepted.id


def test_replanned_assignment_child_cannot_add_a_stop_after_queue_creation(
    tmp_path, postgres_engine
):
    sessions, lifecycle, adapter, service, _idle, installed, nodes = (
        _exact_cleanup_profile(tmp_path, engine=postgres_engine)
    )
    run = started_recipe(
        sessions,
        lifecycle,
        installed.owner_id,
        nodes,
        request_id=str(uuid4()),
        alias="reviewed-endpoint",
    )
    with sessions.begin() as session:
        row = session.get(RecipeRun, run.owner_id)
        assert row is not None
        row.route_state = "withdrawn"
        installation = session.get(RecipeInstallation, installed.owner_id)
        assert installation is not None
        revision = session.get(CatalogDocumentRevision, installation.recipe_revision_id)
        assert revision is not None
        selector = f"{revision.publisher}/{revision.slug}"
    profile = service.create(
        FleetProfileInput.model_validate(
            {
                "name": "Restore serving",
                "assignments": [
                    {
                        "recipe_selector": selector,
                        "spark_ids": list(nodes),
                        "desired_state": "running",
                        "assignment_name": "reviewed-endpoint",
                    }
                ],
            }
        ),
        actor="admin",
    )
    preview = service.preview(profile.id)
    assert preview.allowed
    assert preview.summary.stops == preview.summary.starts == 1
    accepted = service.apply(
        profile.id,
        request_key=str(uuid4()),
        actor="admin",
    )
    replacement = _replace_run(sessions, run.owner_id)
    with sessions.begin() as session:
        # Keep a complete stop contract for the replacement: this regression
        # targets consent, not rejection of an incomplete reservation record.
        for reservation in session.scalars(
            select(ResourceReservation).where(
                ResourceReservation.owner_kind == "run",
                ResourceReservation.owner_id == run.owner_id,
            )
        ):
            reservation.owner_id = replacement
    with sessions() as session:
        before_jobs = set(session.scalars(select(Job.id)))
    # The worker already chose this assignment. Run/Switch's fresh plan now
    # discovers a different stop; the profile must not approve that new effect.
    assignment = preview.resolved_assignments[0]
    with not_adopted():
        adapter._start_child(
            accepted.id,
            FleetProfileSwitchQueueItem(kind="run", id=assignment.id),
            (assignment,),
            tuple(nodes),
            "admin",
            1,
            accepted.progress.workload_intent_ordinal,
        )
    with sessions() as session:
        changed = session.get(RecipeRun, replacement)
        assert changed is not None
        assert changed.state == "running"
        assert set(session.scalars(select(Job.id))) == before_jobs


@pytest.mark.parametrize("locked_model", [Job, AgentOperation])
def test_superseded_child_contention_is_parked_without_holding_admission(
    tmp_path, postgres_engine, locked_model
):
    sessions, lifecycle, _adapter, service, profile, installed, _nodes = (
        _exact_cleanup_profile(tmp_path, engine=postgres_engine)
    )
    start_plan = lifecycle.preview_run(installed.owner_id, "pending-endpoint")
    pending = lifecycle.start(
        start_plan,
        plan_digest=start_plan.plan_digest,
        actor="admin",
        request_id=str(uuid4()),
    )
    api, codec = _client(sessions, profiles=service)
    headers = _headers(codec, "administrator")
    preview = api.post(f"/api/profile/{profile.number}/preview", headers=headers).json()
    assert preview["allowed"]
    assert preview["effects"]["superseded"]
    with sessions() as session:
        ordinals = tuple(
            session.scalars(
                select(AgentNode.workload_intent_ordinal).order_by(AgentNode.node_id)
            )
        )
    attempted = threading.Event()
    request_body = {
        "request_key": str(uuid4()),
    }
    prefix = f"SELECT {locked_model.__tablename__}."
    lock_statements: list[str] = []
    request_backend: list[int] = []

    def names_locked_owner(value: object) -> bool:
        if isinstance(value, str):
            return value == pending.id
        if isinstance(value, Mapping):
            return any(names_locked_owner(item) for item in value.values())
        if isinstance(value, tuple | list):
            return any(names_locked_owner(item) for item in value)
        return False

    def before_lock(connection, _cursor, statement, parameters, _context, _many):
        is_job_write = locked_model is Job and statement.startswith("UPDATE jobs ")
        is_operation_write = statement.startswith("UPDATE agent_operations ")
        is_row_lock = (
            statement.startswith(prefix)
            and "FOR UPDATE" in statement
            and (
                locked_model is Job
                or f"{locked_model.__tablename__}.parent_job_id IN" in statement
            )
        )
        if (is_job_write or is_operation_write or is_row_lock) and names_locked_owner(
            parameters
        ):
            # Capture parameterless SQL and the exact requesting backend. A
            # failure must identify the wait rather than guess from its owner.
            lock_statements.append(statement[:512])
            request_backend[:] = [
                connection.connection.driver_connection.info.backend_pid
            ]
            attempted.set()

    locker = sessions()
    locked_id = (
        pending.id
        if locked_model is Job
        else locker.scalar(
            select(AgentOperation.id).where(AgentOperation.parent_job_id == pending.id)
        )
    )
    assert locked_id is not None
    locked_owner = locker.get(locked_model, locked_id, with_for_update=True)
    assert locked_owner is not None
    locker_pid = backend_pid(locker)
    if isinstance(locked_owner, AgentOperation):
        assert locked_owner.parent_job_id == pending.id
    # The canonical child lock declares the complete exact parent scope, not
    # individual child IDs. Its bound parent includes this verified locked row.
    event.listen(postgres_engine, "before_cursor_execute", before_lock)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                api.post,
                f"/api/profile/{profile.number}/load",
                headers=headers,
                json=request_body,
            )
            try:
                assert attempted.wait(timeout=30)
                # The lock is still held. Admission must park the reviewed
                # intent now, not wait for the worker whose effects it is
                # trying to supersede. Proven by behaviour, not wall-clock.
                waits = lock_waits_behind(sessions, locker_pid, future)
                if waits:
                    locker.rollback()  # release the waiter so failure is prompt
                assert not waits, (
                    f"admission waited while {locked_model.__name__} stayed locked; "
                    f"SQL={lock_statements!r}; request={request_backend!r}; "
                    f"waits={waits!r}"
                )
                response = future.result()
                assert response.status_code == 202, response.text
                # Lost-response replay reconnects to the same parked intent
                # while its exact superseded owner is still locked.
                replaying = pool.submit(
                    api.post,
                    f"/api/profile/{profile.number}/load",
                    headers=headers,
                    json=request_body,
                )
                waits = lock_waits_behind(sessions, locker_pid, replaying)
                if waits:
                    locker.rollback()  # release the waiter so failure is prompt
                assert not waits, f"replay waited on the held owner: {waits!r}"
                replay = replaying.result()
                assert replay.status_code == 202, replay.text
                assert replay.json()["id"] == response.json()["id"]
                assert replay.json()["request_key"] == request_body["request_key"]
                with sessions.begin() as admission:
                    scope = tuple(admission.scalars(select(AgentNode.node_id)))
                    # This independent SQL transaction can bump every node's
                    # capacity version before the locker rolls back: the HTTP
                    # request retained its receipt, not its admission
                    # transaction.
                    expected = read_node_capacity_versions(admission, scope)
                    bump_node_capacity(
                        admission, expected, holder="profile-contention-proof"
                    )
                with sessions() as session:
                    assert (
                        len(tuple(session.scalars(select(FleetProfileApplication))))
                        == 1
                    )
                    parked = session.scalar(select(FleetProfileApplication))
                    assert parked is not None
                    assert parked.state == "queued"
                    assert parked.progress["admission_pending"] is True
                    assert (
                        tuple(
                            session.scalars(
                                select(AgentNode.workload_intent_ordinal).order_by(
                                    AgentNode.node_id
                                )
                            )
                        )
                        == ordinals
                    )
            finally:
                locker.rollback()
    finally:
        locker.close()
        event.remove(postgres_engine, "before_cursor_execute", before_lock)
    assert service.tick()
    with sessions() as session:
        accepted = tuple(session.scalars(select(FleetProfileApplication)))
        assert len(accepted) == 1
        assert accepted[0].request_key == request_body["request_key"]
        assert accepted[0].progress["admission_pending"] is False


@pytest.mark.parametrize("fault_count", [1, 3])
def test_unreadable_review_binding_reobserves_changed_owner_plan_without_unreviewed_effect(
    postgres_engine, tmp_path, fault_count
):

    sessions, api, _codec, headers, original = _stopping_profile_api(
        tmp_path, postgres_engine
    )
    token = tmp_path / "token"
    token.touch(mode=0o600)
    token.write_text(headers["Authorization"].removeprefix("Bearer "))
    calls = []
    remaining_faults = [fault_count]
    changed = [False]
    shown = []

    class Response(io.BytesIO):
        def __init__(self, response, content):
            super().__init__(content)
            self.status = response.status_code
            self.headers = Message()
            for name, value in response.headers.items():
                self.headers[name] = value

        def __exit__(self, *args: object) -> None:
            self.close()

    def opener(request, *, timeout):
        method = request.get_method()
        path = request.full_url.removeprefix("https://forge.example.test")
        payload = json.loads(request.data) if request.data else None
        calls.append((method, path, payload))
        response = api.request(
            method, path, headers=dict(request.header_items()), content=request.data
        )
        content = response.content
        if path.endswith("/preview"):
            preview = response.json()
            if remaining_faults[0]:
                remaining_faults[0] -= 1
                preview.pop("effects_digest")
                if not changed[0]:
                    edited = api.put(
                        "/api/profile/1",
                        headers=headers,
                        json={
                            "name": "Changed while observation was unreadable",
                            "expected_revision": 1,
                        },
                    )
                    assert edited.status_code == 200
                    changed[0] = True
            else:
                shown.append(preview["effects_digest"])
            content = json.dumps(preview).encode()
        if path.endswith("/load"):
            assert isinstance(payload, dict)
            assert shown
            assert payload["review"]["effects_digest"] == shown[-1]
            assert payload["review"]["effects_digest"] != original["effects_digest"]
        return Response(response, content)

    client = ControlClient("https://forge.example.test", token, opener=opener)
    args = cli._parser().parse_args(("--json", "profile", "load", "--yes", "--detach"))
    key = str(uuid4())

    def load():
        return _review_and_submit_profile_load(
            client, 1, args, lambda: key, question="Load?", review_when_confirmed=True
        )

    result = load()
    if fault_count == 3:
        assert result == {}
        assert all(not path.endswith("/load") for _method, path, _payload in calls)
        with sessions() as session:
            assert not list(session.scalars(select(FleetProfileApplication)))
        result = load()
    assert result["request_key"] == key
    with sessions() as session:
        accepted = list(session.scalars(select(FleetProfileApplication)))
        assert len(accepted) == 1
        assert accepted[0].id == result["id"]
    # A distinct request is immediately admitted; the review faults created no gate.
    fresh = api.post(
        "/api/profile/1/load", headers=headers, json={"request_key": str(uuid4())}
    )
    assert fresh.status_code == 202
    assert fresh.json()["id"] != result["id"]


@pytest.mark.parametrize("lookup_outage", [False, True])
@pytest.mark.parametrize("review", [False, True])
def test_conflict_observes_original_owner_receipt_without_effect_replay(
    postgres_engine, tmp_path, monkeypatch, lookup_outage, review
):

    sessions, api, _codec, headers, _preview = _stopping_profile_api(
        tmp_path, postgres_engine
    )
    token = tmp_path / "token"
    token.touch(mode=0o600)
    token.write_text(headers["Authorization"].removeprefix("Bearer "))
    calls = []
    outage = [lookup_outage]
    elapsed = [0.0]
    submission_budget = 3.0

    def sleep(delay):
        assert delay > 0
        elapsed[0] += delay
        assert elapsed[0] <= submission_budget

    monkeypatch.setattr("time.monotonic", lambda: elapsed[0])
    monkeypatch.setattr("time.sleep", sleep)

    class Response(io.BytesIO):
        def __init__(self, status, content):
            super().__init__(content)
            self.status = status
            self.headers = Message()
            self.headers["Content-Type"] = "application/json"

        def __exit__(self, *args: object) -> None:
            self.close()

    def opener(request, *, timeout):
        method = request.get_method()
        path = request.full_url.removeprefix("https://forge.example.test")
        calls.append((method, path))
        response = api.request(
            method, path, headers=dict(request.header_items()), content=request.data
        )
        if path.endswith("/load"):
            assert response.status_code == 202
            # The owner's receipt is durable; the peer's status projection is stale.
            return Response(409, b'{"detail":"Receipt observation unavailable"}')
        if method == "GET" and outage[0]:
            assert 0 < timeout <= submission_budget - elapsed[0]
            return Response(503, b'{"detail":"Receipt observation unavailable"}')
        return Response(response.status_code, response.content)

    client = ControlClient(
        "https://forge.example.test", token, opener=opener, timeout_seconds=1
    )
    args = cli._parser().parse_args(("--json", "profile", "load", "--yes", "--detach"))
    key = str(uuid4())
    result = _review_and_submit_profile_load(
        client, 1, args, lambda: key, question="Load?", review_when_confirmed=review
    )
    submission_calls = ([("POST", "/api/profile/1/preview")] if review else []) + [
        ("POST", "/api/profile/1/load")
    ]
    assert calls[: len(submission_calls)] == submission_calls
    observation_calls = calls[len(submission_calls) :]
    assert observation_calls
    assert all(
        (method, path) == ("GET", f"/api/profile/1/requests/{key}")
        for method, path in observation_calls
    )
    # Transport retries and receipt polls share a time budget, not a GET count.
    assert elapsed[0] <= args.submission.timeout_seconds == submission_budget
    if lookup_outage:
        assert elapsed[0] > 0
    with sessions() as session:
        [accepted] = list(session.scalars(select(FleetProfileApplication)))
        assert accepted.request_key == key
        if lookup_outage:
            assert result == {}
            assert args.submission.operation_id is None
        else:
            assert result["id"] == accepted.id
            assert args.submission.operation_id == accepted.id
        accepted_id = accepted.id
    outage[0] = False
    # A fresh observer immediately recovers the same operation, with no replay.
    observed = client.request("GET", f"/api/profile/1/requests/{key}")
    assert observed["id"] == accepted_id
    fresh = api.post(
        "/api/profile/1/load", headers=headers, json={"request_key": str(uuid4())}
    )
    assert fresh.status_code == 202
    assert fresh.json()["id"] != accepted_id

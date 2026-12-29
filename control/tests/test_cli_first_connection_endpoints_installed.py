"""Installed CLI auth and profile endpoint discovery against the real API."""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from cluster_profiles.cli_json_contract import DocumentKind
from tests.token_support import TokenCodec
from vonk_agent_protocol.state_machines import (
    DesiredAssignmentState,
    ObservedAssignmentState,
)
from vonk_agent_protocol.wire_model import canonical_message
from vonk_control.api.application import create_app
from vonk_control.auth import Actor
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
    FleetProfileIntendedConfiguration,
)
from vonk_control.fleet_profile_contract.assessment import (
    FleetProfileAssignmentPreview,
    FleetProfilePlanSummary,
    FleetProfileScopePreview,
)
from vonk_control.fleet_profile_contract.definitions import (
    FleetProfileAssignment,
    FleetProfileAssignmentInput,
    FleetProfileNode,
    FleetProfileScope,
)
from vonk_control.fleet_profile_contract.effects import FleetProfileEffects
from vonk_control.fleet_profile_contract.endpoints import FleetProfileEndpointsView
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.fleet_profiles.projection_support import (
    _digest,
    _profile_document,
    _roster_digest,
)
from vonk_control.fleet_profiles.service import FleetProfileService
from vonk_control.fleet_projection.service import FleetProjection
from vonk_control.jobs.queue import JobService
from vonk_control.model_primitives import Base
from vonk_control.models.cache import RecipeBuild
from vonk_control.models.catalog import CatalogDocument, CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.models.fleet import (
    FleetProfile,
    FleetProfileApplication,
    FleetProfileSelection,
)
from vonk_control.models.mapping import ClusterMapping, ClusterMappingNode
from vonk_control.operation_api.durable import durable_operation_services
from vonk_control.stored.json_values import write_guard_mode

from .conftest import load_tools_module
from .fleet_profiles_support import _installed_pair_plan
from .recipe_routes_support import NOW as ROUTE_NOW
from .recipe_routes_support import atomic_service
from .recipe_routes_support import setup as setup_routes
from .test_profile_load_installed_cli import (
    _https_api_peer,
    _process_environment,
)

pytest_plugins = ("tests.test_profile_load_installed_cli",)

_TOKEN_KEY = b"first-connection-and-profile-endpoints-key"
_CLI_ENDPOINTS = load_tools_module("vonkctl_json_contract").DOCUMENTS[
    DocumentKind.PROFILE_ENDPOINTS
]


def _api(
    sessions: sessionmaker[Session],
    route_root: Path,
    *,
    profiles: FleetProfileService | None = None,
    projection_now: datetime = ROUTE_NOW,
) -> tuple[TestClient, TokenCodec]:
    codec = TokenCodec(_TOKEN_KEY)

    def clock():
        return projection_now

    profile_service = profiles or FleetProfileService(sessions, clock=clock)
    operations = durable_operation_services(
        sessions,
        route_root,
        clock=clock,
        cursors=codec.cursor_codec(),
        profile_endpoint_intent=profile_service.endpoint_intent,
    )
    app = create_app(
        jobs=JobService(sessions, clock=clock),
        tokens=codec,
        fleet_projection=FleetProjection(sessions, clock=clock),
        operations=operations,
        fleet_profiles=profile_service,
        now=lambda: 100,
    )
    return TestClient(app), codec


def _run_json(
    executable: Path,
    arguments: tuple[str, ...],
    environment: dict[str, str],
    cwd: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(executable), *arguments],
        env=environment,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )


def _credentials_environment(
    tmp_path: Path,
    url: str,
    certificate: Path,
    token: str,
) -> dict[str, str]:
    token_path = tmp_path / (
        f"controller-token-{hashlib.sha256(token.encode()).hexdigest()[:12]}"
    )
    environment = _process_environment(
        tmp_path,
        url,
        certificate,
        {"Authorization": f"Bearer {token}"},
    )
    token_path.write_text(token, encoding="utf-8")
    token_path.chmod(0o600)
    environment["VONK_CONTROL_TOKEN_FILE"] = str(token_path)
    return environment


@pytest.mark.lane
def test_installed_cli_first_connection_requires_a_valid_controller_token(
    installed_vonkctl: Path,
    postgres_engine,
    tmp_path: Path,
) -> None:
    """A missing or rejected credential never becomes an authorized fleet read."""

    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    api, codec = _api(sessions, tmp_path / "unused-routes")
    valid_token = codec.issue(Actor("viewer", "viewer"), ttl_seconds=1_000, now=0)
    expired_token = codec.issue(Actor("viewer", "viewer"), ttl_seconds=1, now=0)
    wrong_issuer_token = TokenCodec(b"x" * 32).issue(
        Actor("viewer", "viewer"), ttl_seconds=1_000, now=0
    )
    with _https_api_peer(tmp_path, api, {"Authorization": f"Bearer {valid_token}"}) as (
        url,
        certificate,
        peer,
    ):
        base_environment = _credentials_environment(
            tmp_path, url, certificate, valid_token
        )

        missing_environment = dict(base_environment)
        missing_environment.pop("VONK_CONTROL_TOKEN_FILE")
        missing = _run_json(
            installed_vonkctl,
            ("--check-connection", "--json"),
            missing_environment,
            tmp_path,
        )
        assert missing.returncode == 2
        missing_document = json.loads(missing.stdout)
        assert "nodes" not in missing_document
        assert not peer.calls

        for token, label in (
            (expired_token, "expired"),
            (wrong_issuer_token, "wrong issuer"),
        ):
            rejected = _run_json(
                installed_vonkctl,
                ("--check-connection", "--json"),
                _credentials_environment(tmp_path, url, certificate, token),
                tmp_path,
            )
            assert rejected.returncode == 2, label
            json.loads(rejected.stdout)
            assert token not in rejected.stdout + rejected.stderr
            assert peer.calls[-1] == ("GET", "/api/fleet", None)

        connected = _run_json(
            installed_vonkctl,
            ("--check-connection", "--json"),
            base_environment,
            tmp_path,
        )

    assert connected.returncode == 0, connected.stdout + connected.stderr
    assert json.loads(connected.stdout)["authorized_read"] == "/api/fleet"
    assert connected.stdout.endswith("\n")
    assert not connected.stderr
    assert peer.calls == [
        ("GET", "/api/fleet", None),
        ("GET", "/api/fleet", None),
        ("GET", "/api/fleet", None),
    ]


def _seed_profile_application_for_run(
    sessions: sessionmaker[Session],
    run_id: str,
    *,
    profile_number: int = 1,
    desired_state: DesiredAssignmentState = DesiredAssignmentState.RUNNING,
    alias: str | None = None,
    selected: bool = False,
) -> tuple[FleetProfileService, str, str, str]:
    """Persist a reviewed profile owner bound to the exact published run."""

    profile_id = str(uuid4())
    application_id = str(uuid4())
    assignment_id = str(uuid4())
    with sessions.begin() as session:
        run = session.get(RecipeRun, run_id)
        assert run is not None
        installation = session.get(RecipeInstallation, run.installation_id)
        mapping = session.get(ClusterMapping, run.mapping_id)
        assert installation is not None
        assert mapping is not None
        revision = session.get(CatalogDocumentRevision, installation.recipe_revision_id)
        assert revision is not None
        recipe = session.get(CatalogDocument, revision.document_id)
        build = session.get(RecipeBuild, installation.recipe_build_id)
        assert recipe is not None
        assert build is not None
        assignment_alias = (
            None
            if desired_state == DesiredAssignmentState.INSTALLED
            else alias or run.alias
        )

        # The route fixture is intentionally small. Give its installed group the
        # same complete image identity the production owner validates before it
        # will treat a running assignment as current.
        image_digest = "sha256:" + "d" * 64
        build.image_digest = image_digest
        build.oci_layout_sha256 = "e" * 64
        build.image_bytes = 1_024
        installation.image_digest = image_digest
        installation.plan_digest = "f" * 64
        installation.plan = _installed_pair_plan(
            mapping_id=mapping.id,
            build_id=build.id,
            recipe_revision_id=revision.id,
            recipe_digest=revision.content_digest,
        )

        members = tuple(
            session.scalars(
                select(ClusterMappingNode)
                .where(ClusterMappingNode.mapping_id == mapping.id)
                .order_by(ClusterMappingNode.rank)
            )
        )
        node_ids = sorted(member.node_id for member in members)
        saved_assignment = FleetProfileAssignmentInput(
            recipe_selector=f"{recipe.publisher}/{recipe.slug}",
            spark_ids=node_ids,
            assignment_name=assignment_alias,
            desired_state=desired_state,
        )
        profile = FleetProfile(
            id=profile_id,
            number=profile_number,
            revision=1,
            name="Default" if profile_number == 1 else f"Profile {profile_number}",
            description="",
            installation_policy="keep-cached",
            assignments=[saved_assignment.model_dump(mode="json", exclude_none=True)],
            labels={},
            favorite=False,
            created_by="admin",
            created_at=ROUTE_NOW,
            updated_at=ROUTE_NOW,
        )
        profile_digest = _digest(_profile_document(profile))
        assignment = FleetProfileAssignment(
            id=assignment_id,
            recipe_revision_id=revision.id,
            topology_name=mapping.topology_name,
            desired_state=desired_state,
            alias=assignment_alias,
            nodes=[
                FleetProfileNode(
                    node_id=member.node_id,
                    rank=member.rank,
                    role=member.role,
                    endpoint_owner=member.endpoint_owner,
                )
                for member in members
            ],
            recipe_id=recipe.id,
            recipe_title=recipe.title,
        )
        plan = FleetProfilePreview(
            profile_id=profile_id,
            profile_name=profile.name,
            profile_digest=profile_digest,
            profile_revision=profile.revision,
            profile_definition=None,
            allowed=True,
            scope=FleetProfileScopePreview(node_ids=node_ids, idle_node_ids=[]),
            summary=FleetProfilePlanSummary(
                already_correct=0,
                placements=0,
                builds=0,
                distributions=0,
                installs=0,
                starts=0,
                stops=0,
                uninstalls=0,
                blockers=0,
            ),
            assignments=[
                FleetProfileAssignmentPreview(
                    assignment_id=assignment_id,
                    recipe_revision_id=revision.id,
                    recipe_title=recipe.title,
                    desired_state=desired_state,
                    current_state=(
                        ObservedAssignmentState.INSTALLED
                        if desired_state == DesiredAssignmentState.INSTALLED
                        else ObservedAssignmentState.RUNNING
                    ),
                    node_ids=node_ids,
                    actions=[],
                    reasons=[],
                )
            ],
            resolved_assignments=[assignment],
            admission_decisions=[],
            preparation_decisions=[],
            effects=FleetProfileEffects(runs=[], installations=[], superseded=[]),
            steps=[],
            reasons=[],
            generated_at=ROUTE_NOW,
            assessments=[],
            plan_digest="a" * 64,
            effects_digest="a" * 64,
        )
        plan_digest = hashlib.sha256(
            canonical_message(plan.reviewed_decision())
        ).hexdigest()
        plan.plan_digest = plan_digest
        intended = FleetProfileIntendedConfiguration(
            profile_digest=profile_digest,
            reviewed_plan_digest=plan_digest,
            reviewed_application_id=application_id,
            installation_policy="keep-cached",
            scope=FleetProfileScope(node_ids=node_ids),
            assignments=[assignment],
        )
        progress = FleetProfileApplicationProgress(intended_profile=intended)
        session.add(profile)
        session.add(
            FleetProfileApplication(
                id=application_id,
                request_key=str(uuid4()),
                profile_id=profile_id,
                profile_digest=profile_digest,
                plan_digest=plan_digest,
                state="succeeded",
                plan=plan.model_dump(mode="json"),
                current_step=0,
                selection_generation=1 if selected else None,
                progress=progress.model_dump(mode="json"),
                actor="admin",
                created_at=ROUTE_NOW,
                updated_at=ROUTE_NOW,
            )
        )
        if selected:
            session.add(
                FleetProfileSelection(
                    singleton_id=1,
                    generation=1,
                    profile_id=profile_id,
                    profile_revision=profile.revision,
                    application_id=application_id,
                    roster_digest=_roster_digest(node_ids),
                    updated_at=ROUTE_NOW,
                )
            )
    return (
        FleetProfileService(sessions, clock=lambda: ROUTE_NOW),
        profile_id,
        application_id,
        assignment_id,
    )


@pytest.mark.lane
def test_registered_profile_endpoint_binds_database_owner_alias_and_generation(
    postgres_engine,
    tmp_path: Path,
) -> None:
    """The registered API uses loaded SQL ownership for every profile lookup."""

    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    base_routes, _publisher, _applied, run_id = setup_routes(
        tmp_path / "route-fixture", ranks=2, engine=postgres_engine
    )
    route_root = tmp_path / "routes"
    routes = atomic_service(base_routes, route_root, lambda: ROUTE_NOW)
    first_generation = routes.publish_run(run_id)

    profiles, installed_profile_id, _application_id, _installed_assignment_id = (
        _seed_profile_application_for_run(
            sessions,
            run_id,
            profile_number=1,
            desired_state=DesiredAssignmentState.INSTALLED,
        )
    )
    _seed_profile_application_for_run(
        sessions, run_id, profile_number=2, alias="another-profile-model"
    )
    _seed_profile_application_for_run(sessions, run_id, profile_number=3, selected=True)
    api, codec = _api(sessions, route_root, profiles=profiles)
    token = codec.issue(Actor("viewer", "viewer"), ttl_seconds=1_000, now=0)
    headers = {"Authorization": f"Bearer {token}"}

    installed = api.get("/api/profile/1/endpoints", headers=headers)
    assert installed.status_code == 200, installed.text
    installed_view = FleetProfileEndpointsView.model_validate_json(installed.text)
    assert installed_view.profile_id == installed_profile_id
    assert installed_view.application_id is None
    assert installed_view.assignments == []

    unselected = api.get("/api/profile/2/endpoints", headers=headers)
    assert unselected.status_code == 200, unselected.text
    unselected_view = FleetProfileEndpointsView.model_validate_json(unselected.text)
    assert unselected_view.application_id is None
    assert unselected_view.assignments == []

    owned_alias = api.get(
        "/api/profile/3/endpoints",
        params={"alias": "qwen"},
        headers=headers,
    )
    assert owned_alias.status_code == 200, owned_alias.text
    assert owned_alias.json()["assignments"][0]["alias"] == "qwen"

    foreign_alias = api.get(
        "/api/profile/3/endpoints",
        params={"alias": "another-profile-model"},
        headers=headers,
    )
    assert foreign_alias.status_code == 404
    assert "endpoints" not in foreign_alias.json()

    current = api.get(
        "/api/profile/3/endpoints", params={"alias": "qwen"}, headers=headers
    )
    assert current.status_code == 200, current.text
    current_view = FleetProfileEndpointsView.model_validate_json(current.text)
    assert current_view.assignments is not None
    current_endpoint = current_view.assignments[0].endpoint
    assert current_endpoint is not None
    assert current_endpoint.generation == first_generation.generation

    with sessions.begin() as session:
        owner = session.scalar(
            select(RunNode).where(RunNode.run_id == run_id, RunNode.rank == 0)
        )
        assert owner is not None
        owner.endpoint = {"url": "http://10.0.0.9:8000"}

    replacement = routes.publish_run(run_id)
    assert replacement.generation > first_generation.generation
    refreshed = api.get(
        "/api/profile/3/endpoints", params={"alias": "qwen"}, headers=headers
    )
    assert refreshed.status_code == 200, refreshed.text
    refreshed_view = FleetProfileEndpointsView.model_validate_json(refreshed.text)
    assert refreshed_view.assignments is not None
    refreshed_endpoint = refreshed_view.assignments[0].endpoint
    assert refreshed_endpoint is not None
    assert refreshed_endpoint.generation == replacement.generation
    assert refreshed_endpoint.api_base == "https://testserver/v1"
    assert refreshed_endpoint.backend_api_base == "http://10.0.0.9:8000/v1"

    # Without new generations the published route stays published: nothing
    # expires it while the Controller is idle or stalled.
    later_api, later_codec = _api(
        sessions,
        route_root,
        profiles=profiles,
        projection_now=ROUTE_NOW + timedelta(hours=1),
    )
    later_token = later_codec.issue(Actor("viewer", "viewer"), ttl_seconds=1_000, now=0)
    with later_api:
        later = later_api.get(
            "/api/profile/3/endpoints",
            params={"alias": "qwen"},
            headers={"Authorization": f"Bearer {later_token}"},
        )
    assert later.status_code == 200, later.text
    later_view = FleetProfileEndpointsView.model_validate_json(later.text)
    assert later_view.assignments is not None
    assert later_view.assignments[0].state == "published"
    assert later_view.assignments[0].endpoint is not None


@pytest.mark.lane
def test_invalid_profile_history_is_reported_without_false_alias_not_found(
    postgres_engine,
    tmp_path: Path,
) -> None:
    """Unreadable immutable membership stays visible and is never reconstructed."""

    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    base_routes, _publisher, _applied, run_id = setup_routes(
        tmp_path / "route-fixture", ranks=2, engine=postgres_engine
    )
    route_root = tmp_path / "routes"
    routes = atomic_service(base_routes, route_root, lambda: ROUTE_NOW)
    routes.publish_run(run_id)
    profiles, profile_id, application_id, _assignment_id = (
        _seed_profile_application_for_run(
            sessions, run_id, profile_number=1, alias="qwen", selected=True
        )
    )

    with write_guard_mode(strict=False), sessions.begin() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        application.plan = {}

    api, codec = _api(sessions, route_root, profiles=profiles)
    token = codec.issue(Actor("viewer", "viewer"), ttl_seconds=1_000, now=0)
    response = api.get(
        "/api/profile/1/endpoints",
        params={"alias": "qwen"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200, response.text
    view = FleetProfileEndpointsView.model_validate_json(response.text)
    assert view.profile_id == profile_id
    assert view.application_id == application_id
    assert view.assignments is None
    assert view.projection_issue is not None
    assert "stored document is invalid" in view.projection_issue.detail
    with sessions() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        assert application.plan == {}


@pytest.mark.lane
def test_installed_cli_discovers_only_the_published_profile_endpoint_and_revocation(
    installed_vonkctl: Path,
    postgres_engine,
    tmp_path: Path,
) -> None:
    """The endpoint owner, not a guessed global alias, controls discovery."""

    Base.metadata.create_all(postgres_engine)
    sessions = sessionmaker(postgres_engine, expire_on_commit=False)
    base_routes, _publisher, _applied, run_id = setup_routes(
        tmp_path / "route-fixture", ranks=2, engine=postgres_engine
    )
    route_root = tmp_path / "routes"
    routes = atomic_service(base_routes, route_root, lambda: ROUTE_NOW)
    routes.publish_run(run_id)
    profiles, profile_id, application_id, assignment_id = (
        _seed_profile_application_for_run(sessions, run_id, selected=True)
    )
    api, codec = _api(sessions, route_root, profiles=profiles)
    token = codec.issue(Actor("viewer", "viewer"), ttl_seconds=1_000, now=0)
    headers = {"Authorization": f"Bearer {token}"}
    owner_response = api.get("/api/profile/1/endpoints", headers=headers)
    assert owner_response.status_code == 200, owner_response.text
    owner_view = FleetProfileEndpointsView.model_validate_json(owner_response.text)
    assert owner_view.assignments is not None
    assert len(owner_view.assignments) == 1
    loaded_assignment = owner_view.assignments[0]
    endpoint = loaded_assignment.endpoint
    assert endpoint is not None
    assert loaded_assignment.alias is not None

    with _https_api_peer(tmp_path, api, headers) as (url, certificate, peer):
        environment = _credentials_environment(tmp_path, url, certificate, token)
        discovered = _run_json(
            installed_vonkctl,
            ("--json", "--profile", "1", "profile", "endpoint"),
            environment,
            tmp_path,
        )
        assert discovered.returncode == 0, discovered.stderr
        endpoint_view = json.loads(discovered.stdout)
        assert endpoint_view["profile_id"] == profile_id
        assert endpoint_view["application_id"] == application_id
        assert [
            (item["assignment_id"], item["alias"], item["state"])
            for item in endpoint_view["assignments"]
        ] == [(assignment_id, "qwen", "published")]
        published = endpoint_view["assignments"][0]["endpoint"]
        # Clients get the Controller's HTTPS inference gateway; the Spark
        # serving address stays a diagnostic field.
        assert published["api_base"].startswith("https://")
        assert published["api_base"].endswith("/v1")
        assert published["backend_api_base"] == "http://10.0.0.2:8000/v1"
        assert peer.calls == [("GET", "/api/profile/1/endpoints", None)]

        human = _run_json(
            installed_vonkctl,
            ("--profile", "1", "profile", "endpoint", "--wide"),
            environment,
            tmp_path,
        )
        assert human.returncode == 0, human.stdout + human.stderr
        assert (
            "export OPENAI_BASE_URL='" + endpoint.api_base.rstrip("/") + "'"
            in human.stdout
        )
        assert f'model="{loaded_assignment.alias}"' in human.stdout
        assert "vonkctl key create" in human.stdout
        assert token not in human.stdout + human.stderr

        routes.withdraw_run(run_id)
        withdrawn = _run_json(
            installed_vonkctl,
            ("--json", "--profile", "1", "profile", "endpoint"),
            environment,
            tmp_path,
        )

    assert withdrawn.returncode == 0, withdrawn.stderr
    # vonkctl prints the Controller view plus its schema_version stamp.
    withdrawn_view = _CLI_ENDPOINTS.validate_json(withdrawn.stdout)
    assert withdrawn_view.assignments is not None
    assert len(withdrawn_view.assignments) == 1
    assignment = withdrawn_view.assignments[0]
    assert assignment.assignment_id == assignment_id
    assert assignment.state == "withdrawn"
    assert assignment.endpoint is None
    assert peer.calls == [
        ("GET", "/api/profile/1/endpoints", None),
        ("GET", "/api/profile/1/endpoints", None),
        ("GET", "/api/profile/1/endpoints", None),
    ]

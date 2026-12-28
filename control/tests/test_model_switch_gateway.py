"""A switching model alias answers through the retryable gateway placeholder."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from vonk_agent_protocol.route_activation import ActivationMarker
from vonk_agent_protocol.state_machines import (
    DesiredAssignmentState,
    GatewayRouteState,
    RoutePublicationState,
)
from vonk_control.fleet_profile_contract.applications import (
    FleetProfileApplicationProgress,
    FleetProfileIntendedConfiguration,
)
from vonk_control.fleet_profile_contract.assessment import (
    FleetProfilePlanStep,
    FleetProfilePlanSummary,
    FleetProfileScopePreview,
)
from vonk_control.fleet_profile_contract.definitions import (
    FleetProfileAssignment,
    FleetProfileDefinition,
    FleetProfileNode,
    FleetProfileScope,
)
from vonk_control.fleet_profile_contract.effects import FleetProfileEffects
from vonk_control.fleet_profile_contract.review import FleetProfilePreview
from vonk_control.gateway.litellm import (
    MODEL_SWITCHING_API_BASE,
    MODEL_SWITCHING_RETRIES,
    LiteLlmConfig,
    LocalRouteEntry,
)
from vonk_control.gateway.route_bundle_contract import RouteBundleDocument
from vonk_control.gateway.route_runtime import (
    RECIPE_ROUTE_AUTHORITY_ID,
    VerifiedRouteBundle,
    verify_active_route_bundle,
)
from vonk_control.models.execution import RecipeInstallation, RecipeRun, RunNode
from vonk_control.models.fleet import (
    FleetProfile,
    FleetProfileApplication,
    FleetProfileSelection,
)
from vonk_control.models.routes import RoutePublication
from vonk_control.stored.states import RouteHold

from .recipe_routes_support import (
    NOW,
    MutableClock,
    add_running_run,
    atomic_service,
    setup,
)


def _verified_bundle(root: Path) -> VerifiedRouteBundle:
    result = verify_active_route_bundle(root)
    assert isinstance(result, VerifiedRouteBundle)
    return result


def _marker(root: Path) -> ActivationMarker:
    return _verified_bundle(root).marker


def _routes(root: Path) -> RouteBundleDocument:
    routes = _verified_bundle(root).routes
    assert routes is not None
    return routes


def _litellm(root: Path) -> LiteLlmConfig:
    litellm = _verified_bundle(root).litellm
    assert litellm is not None
    return litellm


def _models(root: Path) -> list[str]:
    return [entry.model_name for entry in _litellm(root).model_list]


def _entry(root: Path, alias: str) -> LocalRouteEntry:
    found = [
        entry
        for entry in _litellm(root).model_list
        if isinstance(entry, LocalRouteEntry) and entry.model_name == alias
    ]
    assert len(found) == 1
    return found[0]


def _select_live_profile(service, run_id: str) -> str:
    """Point the selected profile at the live assignment the run serves."""

    with service.sessions.begin() as session:
        run = session.get(RecipeRun, run_id)
        assert run is not None
        installation = session.get(RecipeInstallation, run.installation_id)
        assert installation is not None
        node = session.scalars(
            select(RunNode).where(RunNode.run_id == run_id).order_by(RunNode.rank)
        ).first()
        assert node is not None
        profile_id = str(uuid4())
        application_id = str(uuid4())
        assignment = FleetProfileAssignment(
            id=str(uuid4()),
            recipe_revision_id=installation.recipe_revision_id,
            topology_name="single-node",
            desired_state=DesiredAssignmentState.RUNNING,
            alias=run.alias,
            nodes=[
                FleetProfileNode(
                    node_id=node.node_id,
                    rank=node.rank,
                    role=node.role,
                    endpoint_owner=True,
                )
            ],
            recipe_id=installation.recipe_revision_id,
            recipe_title="Qwen",
        )
        intended = FleetProfileIntendedConfiguration(
            profile_digest="a" * 64,
            reviewed_plan_digest="b" * 64,
            reviewed_application_id=application_id,
            installation_policy="keep-cached",
            scope=FleetProfileScope(node_ids=[node.node_id]),
            assignments=[assignment],
        )
        progress = FleetProfileApplicationProgress(intended_profile=intended)
        plan = FleetProfilePreview(
            profile_id=profile_id,
            profile_name="Default",
            profile_digest="a" * 64,
            profile_revision=1,
            profile_definition=FleetProfileDefinition(name="Default"),
            resolved_assignments=[],
            preparation_decisions=[],
            admission_decisions=[],
            assessments=[],
            effects=FleetProfileEffects(runs=[], installations=[], superseded=[]),
            generated_at=NOW,
            allowed=True,
            scope=FleetProfileScopePreview(
                node_ids=[node.node_id], idle_node_ids=[node.node_id]
            ),
            summary=FleetProfilePlanSummary(
                already_correct=0,
                placements=0,
                builds=0,
                distributions=0,
                installs=0,
                starts=1,
                stops=0,
                uninstalls=0,
                blockers=0,
            ),
            assignments=[],
            preparations=[],
            steps=[
                FleetProfilePlanStep(
                    index=0, kind="switch", node_ids=[node.node_id], label="Switch"
                )
            ],
            reasons=[],
            plan_digest="c" * 64,
            effects_digest="c" * 64,
        )
        session.add(
            FleetProfile(
                id=profile_id,
                number=1,
                revision=1,
                name="Default",
                description="",
                installation_policy="keep-cached",
                assignments=[],
                labels={},
                favorite=False,
                created_by="admin",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()
        session.add(
            FleetProfileApplication(
                id=application_id,
                request_key=str(uuid4()),
                profile_id=profile_id,
                profile_digest="a" * 64,
                plan_digest="c" * 64,
                state="running",
                plan=plan.model_dump(mode="json"),
                current_step=0,
                selection_generation=1,
                progress=progress.model_dump(mode="json"),
                actor="admin",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        session.flush()
        session.add(
            FleetProfileSelection(
                singleton_id=1,
                generation=1,
                profile_id=profile_id,
                profile_revision=1,
                application_id=application_id,
                roster_digest="d" * 64,
                updated_at=NOW,
            )
        )
    return application_id


def _publication(service) -> RoutePublication:
    with service.sessions() as session:
        publication = session.get(RoutePublication, RECIPE_ROUTE_AUTHORITY_ID)
        assert publication is not None
        return publication


def test_switching_profile_alias_keeps_the_retryable_503_until_it_is_served(
    tmp_path: Path,
) -> None:
    clock = MutableClock(NOW)
    base, _publisher, _applied, run_id = setup(
        tmp_path / "fixture", ranks=1, run_alias="chat", clock=clock
    )
    root = tmp_path / "live"
    service = atomic_service(base, root, clock)
    service.publish_run(run_id)
    assert _models(root) == ["chat"]
    assert _entry(root, "chat").litellm_params.num_retries is None

    application_id = _select_live_profile(service, run_id)
    # While the old run still serves the alias, nothing changes and nothing
    # restarts the gateway.
    marker_before = _marker(root)
    assert service.maintain() is False
    assert _models(root) == ["chat"]
    assert _marker(root).generation == marker_before.generation

    service.withdraw_run(run_id, hold=RouteHold.STOP_PENDING)
    bundle = _verified_bundle(root)
    assert _routes(root).routes == {}
    assert _models(root) == ["chat"]
    placeholder = _entry(root, "chat")
    assert placeholder.litellm_params.model == "openai/model-switching"
    assert placeholder.litellm_params.api_base == MODEL_SWITCHING_API_BASE
    assert placeholder.litellm_params.num_retries == MODEL_SWITCHING_RETRIES
    assert placeholder.litellm_params.api_key == "os.environ/LITELLM_UPSTREAM_KEY"
    assert placeholder.model_info is None
    assert LiteLlmConfig.model_validate_json(
        (root / "generations" / bundle.marker.directory / "litellm.json").read_bytes()
    ) == _litellm(root)
    assert _publication(service).state == RoutePublicationState.COMPLETED
    # The placeholder bundle is the standing state of this switching alias.
    assert service.maintain() is False

    # The switch completes with the new run serving the same name.
    new_run = add_running_run(
        service, run_id, alias="chat", route_state="pending", identity=3
    )
    service.publish_run(new_run)
    served = _entry(root, "chat")
    assert served.litellm_params.api_base == "http://10.0.0.3:8000/v1"
    assert served.litellm_params.model != "openai/model-switching"
    assert served.litellm_params.num_retries is None
    assert set(_routes(root).routes) == {"chat"}
    with service.sessions.begin() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        application.state = "succeeded"
    service.withdraw_run(new_run, hold=RouteHold.STOP_PENDING)
    assert _litellm(root).model_list == []
    assert _publication(service).state == RoutePublicationState.ROUTES_WITHDRAWN


@pytest.mark.parametrize("terminal", ["succeeded", "failed", "cancelled", "superseded"])
def test_terminal_profile_application_withdraws_its_switching_placeholder(
    tmp_path: Path, terminal: str
) -> None:
    clock = MutableClock(NOW)
    base, _publisher, _applied, run_id = setup(
        tmp_path / "fixture", ranks=1, run_alias="chat", clock=clock
    )
    root = tmp_path / "live"
    service = atomic_service(base, root, clock)
    service.publish_run(run_id)
    application_id = _select_live_profile(service, run_id)
    service.withdraw_run(run_id, hold=RouteHold.STOP_PENDING)
    assert _models(root) == ["chat"]
    assert _entry(root, "chat").litellm_params.api_base == MODEL_SWITCHING_API_BASE

    with service.sessions.begin() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        application.state = terminal
    assert service.maintain() is True
    assert _litellm(root).model_list == []
    assert _marker(root).state == GatewayRouteState.MAINTENANCE
    assert _publication(service).state == RoutePublicationState.ROUTES_WITHDRAWN


@pytest.mark.parametrize("live_state", ["queued", "running", "backoff"])
def test_every_live_profile_application_state_keeps_the_switching_placeholder(
    tmp_path: Path, live_state: str
) -> None:
    clock = MutableClock(NOW)
    base, _publisher, _applied, run_id = setup(
        tmp_path / "fixture", ranks=1, run_alias="chat", clock=clock
    )
    root = tmp_path / "live"
    service = atomic_service(base, root, clock)
    service.publish_run(run_id)
    application_id = _select_live_profile(service, run_id)
    with service.sessions.begin() as session:
        application = session.get(FleetProfileApplication, application_id)
        assert application is not None
        application.state = live_state
    service.withdraw_run(run_id, hold=RouteHold.STOP_PENDING)
    assert _models(root) == ["chat"]
    assert _entry(root, "chat").litellm_params.api_base == MODEL_SWITCHING_API_BASE

"""Inference-only key grants from published accepted recipe interfaces."""

from enum import StrEnum

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker
from vonk_forge_contracts import read_recipe
from vonk_forge_contracts.recipe import (
    RecipeDecisionSettings,
    RecipeDetectionSettings,
)

from vonk_agent_protocol.state_machines import RouteState, RunState
from vonk_control.models.catalog import CatalogDocumentRevision
from vonk_control.models.execution import RecipeInstallation, RecipeRun
from vonk_control.recipe_routes.shared import RecipeRouteNotReady


class GatewayInferenceRoute(StrEnum):
    OPENAI = "openai_routes"
    # LiteLLM v1.103.0: exactly /model/info, /v1/model/info, /model_group/info.
    # The handler lists only the models the calling key may use.
    MODEL_INFO = "model_info_routes"
    SYSTEMONE = "/vllm/systemone"
    DETECT = "/vllm/detect"
    AUDIO_VOICES = "/v1/audio/voices"


# The routes every managed key holds.
BASE_KEY_ROUTES: tuple[str, ...] = (
    GatewayInferenceRoute.OPENAI.value,
    GatewayInferenceRoute.MODEL_INFO.value,
    GatewayInferenceRoute.AUDIO_VOICES.value,
)
# Native inference routes (LiteLLM ``/vllm`` passthroughs) granted per serving run.
NATIVE_INFERENCE_ROUTES: tuple[GatewayInferenceRoute, ...] = tuple(
    route for route in GatewayInferenceRoute if route.value not in BASE_KEY_ROUTES
)


def recipe_key_routes(
    sessions: sessionmaker[Session],
    models: list[str],
    *,
    include_run_ids: frozenset[str] = frozenset(),
) -> list[str]:
    """Resolve native inference routes within the key's existing public model scope.

    Only accepted running interface intents grant native routes. The short read transaction
    ends before the caller contacts LiteLLM. Model ACLs still authorize each call.
    """
    routes: list[str] = list(BASE_KEY_ROUTES)
    statement = (
        select(RecipeRun.alias, CatalogDocumentRevision.document)
        .select_from(RecipeRun)
        .join(RecipeInstallation)
        .join(CatalogDocumentRevision)
        .where(
            RecipeRun.state == RunState.RUNNING,
            or_(
                RecipeRun.route_state.in_(
                    (RouteState.PENDING, RouteState.PUBLISHED, RouteState.FAILED)
                ),
                RecipeRun.id.in_(include_run_ids),
            ),
        )
    )
    if models:
        statement = statement.where(RecipeRun.alias.in_(models))
    with sessions() as session:
        documents = list(session.execute(statement))
    # The native routes LiteLLM's ``/vllm`` passthrough serves, one per settings kind.
    native: set[GatewayInferenceRoute] = set()
    for _alias, document in documents:
        recipe = read_recipe(document)
        if not any(interface.adapter == "openai" for interface in recipe.interfaces):
            continue
        if isinstance(recipe.settings, RecipeDecisionSettings):
            native.add(GatewayInferenceRoute.SYSTEMONE)
        elif isinstance(recipe.settings, RecipeDetectionSettings):
            native.add(GatewayInferenceRoute.DETECT)
    routes.extend(route.value for route in GatewayInferenceRoute if route in native)
    return routes


def require_existing_recipe_routes(
    sessions: sessionmaker[Session], run_ids: frozenset[str]
) -> None:
    """Workers may withdraw routes, but only the API can expose a new route.

    Withdrawal can retain previously published routes without gateway authority.
    A new or recovering route waits for the API's durable publication path.
    """
    with sessions() as session:
        confirmed = frozenset(
            session.scalars(
                select(RecipeRun.id).where(
                    RecipeRun.id.in_(run_ids),
                    RecipeRun.route_state.in_(
                        (RouteState.PUBLISHED, RouteState.FAILED)
                    ),
                    RecipeRun.route_generation.is_not(None),
                )
            )
        )
    if confirmed != run_ids:
        raise RecipeRouteNotReady("route publication waits for the control API")

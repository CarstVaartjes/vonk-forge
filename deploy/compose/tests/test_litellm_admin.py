import json
from pathlib import Path
from typing import Any

import pytest

from deploy.compose.tests.test_agent_ingress import (
    _adapted_caddy,
    _adapted_development_caddy,
    _environment,
    _rendered,
    _routes_with_handlers,
    _server_on_port,
)
from vonk_control.gateway.route_grants import (
    NATIVE_INFERENCE_ROUTES,
    GatewayInferenceRoute,
)

ROOT = Path(__file__).resolve().parents[3]
MODEL_LIST_MATCH = [
    {
        "method": ["GET"],
        "path": ["/v1/models", "/v1/model/info", "/v1/audio/voices"],
    }
]
RELAY_MODEL_LIST_MATCH = [{"method": ["GET"], "path": ["/v1/models", "/v1/model/info"]}]


def _upstream(route: dict[str, Any]) -> str | None:
    encoded = json.dumps(route, sort_keys=True)
    for candidate in ("litellm:4000", "control-api:8000"):
        if candidate in encoded:
            return candidate
    return None


def _path_patterns(route: dict[str, Any]) -> list[str]:
    return [
        path for matcher in route.get("match", []) for path in matcher.get("path", [])
    ]


def _reverse_proxy_dials(value: object) -> list[str]:
    dials: list[str] = []
    if isinstance(value, dict):
        if value.get("handler") == "reverse_proxy":
            dials.extend(upstream["dial"] for upstream in value["upstreams"])
        for child in value.values():
            dials.extend(_reverse_proxy_dials(child))
    elif isinstance(value, list):
        for child in value:
            dials.extend(_reverse_proxy_dials(child))
    return dials


def _route_for_path(adapted: dict[str, Any], *, port: int, path: str) -> dict[str, Any]:
    routes = _routes_with_handlers(_server_on_port(adapted, port)["routes"])
    # The route that serves the path, not the response-header policy for it.
    return next(
        route
        for route in routes
        if path in _path_patterns(route) and _reverse_proxy_dials(route)
    )


def _assert_litellm_route_proxies_directly(route: dict[str, Any]) -> None:
    # No request-time lease gate: a stalled Controller must not darken inference.
    # The large-body key check asks LiteLLM itself, never the Controller.
    assert set(_reverse_proxy_dials(route)) == {"litellm:4000"}


def test_every_browser_litellm_route_proxies_without_a_lease_gate() -> None:
    for adapted in (
        _adapted_caddy(_environment()),
        _adapted_development_caddy(),
    ):
        _assert_litellm_route_proxies_directly(
            _route_for_path(adapted, port=8080, path="/v1/*")
        )
        _assert_litellm_route_proxies_directly(
            _route_for_path(adapted, port=8080, path="/litellm/*")
        )


def test_every_caddyfile_has_a_v1_only_internal_inference_edge() -> None:
    for adapted in (
        _adapted_caddy(_environment()),
        _adapted_development_caddy(),
    ):
        edge = _server_on_port(adapted, 8081)
        routes = edge["routes"]

        assert edge["listen"] == [":8081"]
        assert [route.get("match") for route in routes] == [
            [{"path": ["/internal/model-switching", "/internal/model-switching/*"]}],
            MODEL_LIST_MATCH,
            [{"path": ["/v1/images/*"]}],
            [{"path": ["/v1/videos", "/v1/videos/*"]}],
            [
                {
                    "method": ["POST", "DELETE"],
                    "path": [
                        "/v1/audio/voices",
                        "/v1/audio/voices/*",
                        "/v1/audio/speech",
                    ],
                }
            ],
            [{"path": ["/v1/*"]}],
            None,
        ]
        switching = json.dumps(routes[0], sort_keys=True)
        assert '"Retry-After": ["5"]' in switching
        assert '"status_code": 503' in switching
        for index in range(1, 5):
            assert _reverse_proxy_dials(routes[index]) == ["control-api:8000"]
        _assert_litellm_route_proxies_directly(routes[5])
        assert routes[-1]["handle"] == [
            {"handler": "static_response", "status_code": 404}
        ]


def test_native_litellm_admin_has_a_writable_root_path_and_preserves_auth_health() -> (
    None
):
    service = _rendered("compose.yaml")["services"]["litellm"]

    assert service["environment"] == {
        "DISABLE_ADMIN_UI": "False",
        "HOME": "/root",
        "LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS": "True",
        "LITELLM_LOCAL_AUTOROUTER_PRESETS": "True",
        "LITELLM_LOCAL_BLOG_POSTS": "True",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "LITELLM_DATABASE_URL_FILE": "/run/vonk-normalized-secrets/litellm-database-url",
        "LITELLM_MASTER_KEY_FILE": "/run/vonk-normalized-secrets/litellm-master-key",
        "LITELLM_UPSTREAM_KEY_FILE": "/run/vonk-normalized-secrets/litellm-upstream-key",
        "LITELLM_UI_PATH": "/tmp/litellm-ui",
        "PRISMA_QUERY_ENGINE_BINARY": "/opt/vonk-litellm/prisma/query-engine",
        "SERVER_ROOT_PATH": "/litellm",
        "STORE_MODEL_IN_DB": "False",
        "XDG_CACHE_HOME": "/root/.cache",
    }
    assert service["read_only"] is True
    assert service["tmpfs"] == [
        "/tmp",
        "/root:exec,mode=0700,uid=10002,gid=10001",
    ]
    assert service.get("secrets", []) == []
    assert any(
        volume["target"] == "/run/vonk-normalized-secrets"
        and volume["source"] == "normalized-private-keys"
        for volume in service["volumes"]
    )
    assert "/health/readiness" in json.dumps(service["healthcheck"])


def test_caddy_routes_native_ui_before_spa_and_blocks_dynamic_model_authority() -> None:
    adapted = _adapted_caddy(_environment())
    routes = _routes_with_handlers(_server_on_port(adapted, 8080)["routes"])

    inference = next(
        (index, route)
        for index, route in enumerate(routes)
        if "/v1/*" in _path_patterns(route) and _upstream(route)
    )
    model_guard = next(
        (index, route)
        for index, route in enumerate(routes)
        if "/litellm/model/*" in _path_patterns(route)
    )
    native_ui = next(
        (index, route)
        for index, route in enumerate(routes)
        if "/litellm/*" in _path_patterns(route) and _upstream(route) == "litellm:4000"
    )
    spa = next(
        (index, route)
        for index, route in enumerate(routes)
        if not route.get("match")
        and _upstream(route) == "control-api:8000"
        and "default-src" in json.dumps(route)
    )
    listings = next(
        (index, route)
        for index, route in enumerate(routes)
        if route.get("match") == MODEL_LIST_MATCH
    )

    assert listings[0] < inference[0]
    assert _reverse_proxy_dials(listings[1]) == ["control-api:8000"]
    assert inference[1]["match"] == [{"path": ["/v1/*"]}]
    assert _upstream(inference[1]) == "litellm:4000"
    assert model_guard[1]["match"] == [
        {
            "method": ["POST", "PUT", "PATCH", "DELETE"],
            "path": [
                "/litellm/model",
                "/litellm/model/*",
                "/litellm/model_group",
                "/litellm/model_group/*",
                "/litellm/config",
                "/litellm/config/*",
            ],
        }
    ]
    assert "static_response" in json.dumps(model_guard[1])
    assert "403" in json.dumps(model_guard[1])
    assert model_guard[0] < native_ui[0] < spa[0]


def test_every_runtime_config_enables_ui_but_keeps_database_models_disabled() -> None:
    bootstrap = json.loads(
        (ROOT / "deploy/compose/litellm/bootstrap-config.json").read_text()
    )
    assert bootstrap["general_settings"]["disable_admin_ui"] is False
    assert bootstrap["general_settings"]["store_model_in_db"] is False


def test_controller_relay_forwards_only_key_routes_and_native_model_reads() -> None:
    relay = _server_on_port(_adapted_caddy(_environment()), 8087)

    assert relay["listen"] == [":8087"]
    assert [route.get("match") for route in relay["routes"]] == [
        [
            {
                "path": [
                    "/key/generate",
                    "/key/list",
                    "/key/info",
                    "/key/update",
                    "/key/delete",
                ]
            }
        ],
        RELAY_MODEL_LIST_MATCH,
        None,
    ]
    assert _reverse_proxy_dials(relay["routes"][:2]) == ["litellm:4000"] * 2
    assert relay["routes"][-1]["handle"] == [
        {"handler": "static_response", "status_code": 404}
    ]


@pytest.mark.parametrize("native", NATIVE_INFERENCE_ROUTES)
def test_native_paths_rewrite_before_the_authenticated_gateway(
    native: GatewayInferenceRoute,
) -> None:
    adapted = _adapted_development_caddy()
    public = "/v1" + native.value.removeprefix("/vllm")
    for port in (8080, 8081):
        inference = _route_for_path(adapted, port=port, path="/v1/*")
        routes = _routes_with_handlers([inference])
        rewrite = next(
            route
            for route in routes
            if public in _path_patterns(route)
            and route["handle"][0]["handler"] == "rewrite"
        )
        assert rewrite["handle"] == [{"handler": "rewrite", "uri": native.value}]
        _assert_litellm_route_proxies_directly(inference)

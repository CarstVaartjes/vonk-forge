import http.client
import json
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from deploy.compose.tests.test_agent_ingress import (
    DEV_CADDY_IMAGE,
    DEV_CADDYFILE,
    _adapted_caddy,
    _adapted_development_caddy,
    _caddy_snippet,
    _environment,
    _rendered,
    _require_docker_runtime,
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
RELAY_AUDIO_SPEECH_MATCH = [{"method": ["POST"], "path": ["/v1/audio/speech"]}]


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
            [{"path": ["/v1/jobs", "/v1/jobs/*"]}],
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
        for index in range(1, 6):
            assert _reverse_proxy_dials(routes[index]) == ["control-api:8000"]
        _assert_litellm_route_proxies_directly(routes[6])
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
        RELAY_AUDIO_SPEECH_MATCH,
        None,
    ]
    assert _reverse_proxy_dials(relay["routes"][:3]) == ["litellm:4000"] * 3
    assert relay["routes"][-1]["handle"] == [
        {"handler": "static_response", "status_code": 404}
    ]


def _voice_relay_caddyfile(control_port: int, litellm_port: int) -> str:
    """The real :8080, :8081 and :8087 sites and snippets, dialled at test ports."""
    text = DEV_CADDYFILE.read_text(encoding="utf-8")
    snippets = (
        "edge_headers",
        "edge_guards",
        "litellm_inference_post_paths",
        "app_job_post_paths",
        "app_model_list_paths",
        "app_voice_paths",
        "browser_edge_guards",
        "litellm_large_body_gate",
        "browser_proxy_headers",
        "controller_page_policy",
        "litellm_switching_503",
        "litellm_restart_503",
        "litellm_upstream",
        "litellm_browser_routes",
        "browser_control_proxy",
    )
    blocks = [_caddy_snippet(name) for name in snippets]
    for site in (":8080", ":8081", "http://:8087"):
        match = re.search(
            rf"^{re.escape(site)} \{{\n.*?^\}}\n", text, re.DOTALL | re.MULTILINE
        )
        assert match is not None, site
        blocks.append(match.group(0))
    return "{\n admin off\n auto_https off\n}\n" + "\n".join(blocks).replace(
        "control-api:8000", f"control-api:{control_port}"
    ).replace("litellm:4000", f"litellm:{litellm_port}")


def _published_port(container: str, inner: int) -> int:
    output = subprocess.run(
        ["docker", "port", container, f"{inner}/tcp"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout
    return int(output.splitlines()[0].rsplit(":", 1)[1])


@pytest.mark.needs_docker
@pytest.mark.slow(30)
def test_speech_through_the_real_edges_reaches_litellm_without_looping(
    tmp_path: Path,
) -> None:
    """The real :8080/:8081 -> control-api -> :8087 -> litellm speech path.

    Catches: Caddy's voice route looping a Controller speech relay back to the
    Controller, and the Controller-only :8087 relay not forwarding speech.
    """
    _require_docker_runtime()
    litellm_calls: list[tuple[str, bytes, str | None]] = []
    control_calls: list[tuple[str, bytes]] = []
    ports: dict[str, int] = {}

    class LiteLlmStub(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("content-length", "0"))
            body = self.rfile.read(length)
            litellm_calls.append((self.path, body, self.headers.get("authorization")))
            answer = b'{"ok":true}'
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, format: str, *args: object) -> None:
            return

    class ControlStub(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/healthz":
                self.send_response(200)
                self.send_header("content-length", "0")
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length", "0"))
            body = self.rfile.read(length)
            control_calls.append((self.path, body))
            forward = {
                key: value
                for key, value in self.headers.items()
                if key.lower() not in {"host", "connection"}
            }
            connection = http.client.HTTPConnection(
                "127.0.0.1", ports["relay"], timeout=5
            )
            try:
                connection.request("POST", self.path, body=body, headers=forward)
                response = connection.getresponse()
                answer = response.read()
                status = response.status
            finally:
                connection.close()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, format: str, *args: object) -> None:
            return

    litellm_server = ThreadingHTTPServer(("0.0.0.0", 0), LiteLlmStub)
    control_server = ThreadingHTTPServer(("0.0.0.0", 0), ControlStub)
    threading.Thread(target=litellm_server.serve_forever, daemon=True).start()
    threading.Thread(target=control_server.serve_forever, daemon=True).start()
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        _voice_relay_caddyfile(
            control_server.server_address[1], litellm_server.server_address[1]
        ),
        encoding="utf-8",
    )
    container = f"vonk-speech-relay-{uuid4().hex[:12]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container,
            "--add-host",
            "control-api:host-gateway",
            "--add-host",
            "litellm:host-gateway",
            "-e",
            "VONK_CONTROL_HOSTNAME=control.test.example",
            "-e",
            "VONK_AGENT_PROXY_AUTH=test-proxy-secret",
            "-p",
            "127.0.0.1::8080",
            "-p",
            "127.0.0.1::8081",
            "-p",
            "127.0.0.1::8087",
            "-v",
            f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            DEV_CADDY_IMAGE,
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    try:
        ports["relay"] = _published_port(container, 8087)
        browser_port = _published_port(container, 8080)
        deadline = time.monotonic() + 10
        while True:
            connection = http.client.HTTPConnection(
                "127.0.0.1", browser_port, timeout=3
            )
            try:
                connection.request(
                    "GET", "/healthz", headers={"Host": "control.test.example"}
                )
                if connection.getresponse().status == 200:
                    break
            except (OSError, http.client.HTTPException):
                if time.monotonic() >= deadline:
                    raise
            finally:
                connection.close()
            time.sleep(0.1)

        request_body = b'{"model":"drama-3","voice":"default","input":"hi"}'
        for site in (8080, 8081):
            litellm_calls.clear()
            control_calls.clear()
            connection = http.client.HTTPConnection(
                "127.0.0.1", _published_port(container, site), timeout=5
            )
            try:
                connection.request(
                    "POST",
                    "/v1/audio/speech",
                    body=request_body,
                    headers={
                        "Host": "control.test.example",
                        "Authorization": "Bearer sk-test",
                        "Content-Type": "application/json",
                    },
                )
                response = connection.getresponse()
                answer = response.read()
                assert response.status == 200, (site, response.status, answer)
            finally:
                connection.close()
            assert answer == b'{"ok":true}'
            assert control_calls == [("/v1/audio/speech", request_body)]
            assert litellm_calls == [
                ("/v1/audio/speech", request_body, "Bearer sk-test")
            ]
    finally:
        subprocess.run(
            ["docker", "rm", "-f", container],
            capture_output=True,
            check=False,
            timeout=10,
        )
        control_server.shutdown()
        litellm_server.shutdown()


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

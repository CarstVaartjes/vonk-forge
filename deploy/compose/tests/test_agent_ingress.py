import gzip
import hashlib
import http.client
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID
from vonk_forge_contracts.api import MAX_AUDIO_FILE_BYTES

from vonk_agent_protocol.reason_codes.admission import ControllerErrorCode
from vonk_agent_protocol.telemetry import MAX_TELEMETRY_REPORT_BYTES
from vonk_control.agent_api.common import MAX_RECIPE_IMAGE_BYTES
from vonk_control.api.common import (
    _ARTIFACT_INPUT_UPLOAD,
    _ARTIFACT_OUTPUT_UPLOAD,
    _RECIPE_IMAGE_UPLOAD,
)
from vonk_control.artifact_jobs.api import (
    MAX_ARTIFACT_INPUT_UPLOAD_BYTES,
    MAX_ARTIFACT_OUTPUT_UPLOAD_BYTES,
)
from vonk_control.control_limits import MAX_CONTROL_DOCUMENT_BYTES
from vonk_control.gateway.client_voices import MAX_VOICE_REQUEST_BYTES
from vonk_control.gateway.route_grants import NATIVE_INFERENCE_ROUTES

ROOT = Path(__file__).resolve().parents[3]
DEV_CADDYFILE = ROOT / "deploy/compose/Caddyfile"
DEV_CADDY_IMAGE = "caddy:2.11.7@sha256:3095ad245c353e3bdb27a38f22a095c1cfa9e295ab21c0214c3e72b0e2960525"


def _environment() -> dict[str, str]:
    return os.environ | {
        "CONTROL_API_IMAGE": "example/control-api:1@sha256:" + "c" * 64,
        "CONTROL_WORKER_IMAGE": "example/control-worker:1@sha256:" + "8" * 64,
        "LITELLM_IMAGE": "example/litellm:1@sha256:" + "d" * 64,
        "VONK_CONTROL_HOSTNAME": "control.test.example",
        "VONK_MANAGEMENT_CIDRS": "10.0.0.0/24",
        "VONK_DIRECT_FABRIC_CIDRS": "192.168.100.0/24,192.168.101.0/24",
        "NAS_LAN_IP": "10.0.0.2",
        # The names the Caddy entrypoint derives from the control hostname,
        # for tests that adapt the Caddyfile without the entrypoint.
        "VONK_AGENT_ENROLL_HOSTNAME": "enroll.control.test.example",
        "VONK_AGENT_HOSTNAME": "agents.control.test.example",
    }


def _require_docker_runtime() -> None:
    result = subprocess.run(
        ["docker", "info"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        if os.environ.get("CI"):
            pytest.fail("Docker daemon unavailable")
        pytest.skip("Docker daemon unavailable")


def _rendered(*files: str, environment: dict[str, str] | None = None) -> dict:
    command = ["docker", "compose"]
    for file in files or ("compose.yaml",):
        command.extend(("-f", str(ROOT / "deploy/compose" / file)))
    command.extend(("config", "--format", "json"))
    result = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
        env=environment or _environment(),
    )
    return json.loads(result.stdout)


@pytest.mark.needs_docker
def test_caddy_binary_executes_with_the_deployed_security_boundary() -> None:
    # Break caught: the pinned Caddy executable carries NET_BIND_SERVICE;
    # omitting it from the bounding set rejects exec, even on high ports.
    _require_docker_runtime()
    service = _rendered()["services"]["caddy"]
    command = ["docker", "run", "--rm", "--network", "none", "--read-only"]
    if "user" in service:
        command.extend(("--user", service["user"]))
    for option, field in (
        ("--cap-drop", "cap_drop"),
        ("--cap-add", "cap_add"),
        ("--security-opt", "security_opt"),
    ):
        for value in service.get(field, []):
            command.extend((option, value))
    result = subprocess.run(
        [*command, "--entrypoint", "caddy", service["image"], "version"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _adapted_caddy(environment: dict[str, str], caddyfile: str | None = None) -> dict:
    _require_docker_runtime()
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "-e",
            f"VONK_CONTROL_HOSTNAME={environment['VONK_CONTROL_HOSTNAME']}",
            "-e",
            f"VONK_AGENT_ENROLL_HOSTNAME={environment.get('VONK_AGENT_ENROLL_HOSTNAME', 'enroll.' + environment['VONK_CONTROL_HOSTNAME'])}",
            "-e",
            f"VONK_AGENT_HOSTNAME={environment.get('VONK_AGENT_HOSTNAME', 'agents.' + environment['VONK_CONTROL_HOSTNAME'])}",
            "-e",
            "VONK_AGENT_PROXY_AUTH=test-proxy-secret",
            DEV_CADDY_IMAGE,
            "caddy",
            "adapt",
            "--config",
            "-",
            "--adapter",
            "caddyfile",
        ],
        check=True,
        capture_output=True,
        text=True,
        input=(
            caddyfile
            if caddyfile is not None
            else (ROOT / "deploy/compose/Caddyfile").read_text()
        ),
    )
    return json.loads(result.stdout)


def _server_on_port(adapted: dict, port: int) -> dict:
    suffix = f":{port}"
    return next(
        server
        for server in adapted["apps"]["http"]["servers"].values()
        if any(str(listener).endswith(suffix) for listener in server.get("listen", []))
    )


def _request_body_routes(value: object) -> list[dict]:
    routes: list[dict] = []

    def visit(item: object) -> None:
        if isinstance(item, dict):
            handlers = item.get("handle")
            if isinstance(handlers, list):
                routes.extend(
                    {
                        "match": item.get("match"),
                        "max_size": handler.get("max_size"),
                    }
                    for handler in handlers
                    if isinstance(handler, dict)
                    and handler.get("handler") == "request_body"
                )
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    visit(value)
    return routes


def _routes_with_handlers(value: object) -> list[dict]:
    routes: list[dict] = []

    def visit(item: object) -> None:
        if isinstance(item, dict):
            if isinstance(item.get("handle"), list):
                routes.append(item)
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)

    visit(value)
    return routes


def _proxies_with_preceding_handlers(
    routes: list[dict], preceding: list[dict]
) -> list[tuple[dict, list[dict]]]:
    """Each reverse_proxy below ``routes`` with every handler that runs before it.

    A route list runs in order, so the handlers of an earlier unmatched sibling
    precede a later route (a ``route`` block adapts to one route per line).
    """

    found: list[tuple[dict, list[dict]]] = []
    running = list(preceding)
    for route in routes:
        within = list(running)
        for handler in route.get("handle", []):
            if handler.get("handler") == "reverse_proxy":
                found.append((handler, list(within)))
            if handler.get("handler") == "subroute":
                found.extend(
                    _proxies_with_preceding_handlers(handler["routes"], within)
                )
                within.extend(
                    inner
                    for subroute in handler["routes"]
                    if "match" not in subroute
                    for inner in subroute.get("handle", [])
                )
            within.append(handler)
        if "match" not in route:
            running = within
    return found


def _assert_browser_sanitizer_precedes_each_upstream(value: object) -> None:
    expected_deletes = ["Forwarded", "X-Forwarded-*", "X-Vonk-Agent-*"]
    # LiteLLM: /v1/*, the large-body key check inside it, and /litellm/*.
    # Controller: /v1/models + /v1/model/info, /v1/images/*, /v1/videos*, /v1/jobs*, voices, and fallback.
    expected_upstreams = {
        "litellm:4000": 3,
        "control-api:8000": 6,
    }
    assert isinstance(value, list)
    proxies = _proxies_with_preceding_handlers(value, [])
    for upstream, expected_count in expected_upstreams.items():
        sequences = [
            preceding
            for handler, preceding in proxies
            if handler.get("upstreams") == [{"dial": upstream}]
        ]
        assert len(sequences) == expected_count, (upstream, sequences)
        for preceding in sequences:
            deleted_headers = [
                header
                for handler in preceding
                if handler.get("handler") == "headers"
                for header in handler.get("request", {}).get("delete", [])
            ]
            assert deleted_headers == expected_deletes


def _adapted_development_caddy() -> dict:
    _require_docker_runtime()
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-i",
            "--user",
            "10000:10000",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--tmpfs",
            "/tmp:rw,mode=1777",
            "--tmpfs",
            "/run/vonk-caddy:rw,exec,mode=0700,uid=10000,gid=10000",
            "-e",
            "VONK_AGENT_ENROLL_HOSTNAME=enroll.test.example",
            "-e",
            "VONK_AGENT_HOSTNAME=agents.test.example",
            "-e",
            "VONK_CONTROL_HOSTNAME=vonk-forge.tailnet.test.ts.net",
            "-e",
            "VONK_BACKEND_PORT=8443",
            "-e",
            "VONK_MANAGEMENT_CIDRS=10.0.0.0/24",
            "--entrypoint",
            "/bin/sh",
            DEV_CADDY_IMAGE,
            "-c",
            (
                "printf '%s\\n' 'header_up X-Vonk-Agent-Proxy-Auth test' "
                ">/tmp/vonk-agent-proxy-auth.caddy; "
                "cp /usr/bin/caddy /run/vonk-caddy/caddy; "
                "chmod 0500 /run/vonk-caddy/caddy; "
                "exec /run/vonk-caddy/caddy adapt --config - --adapter caddyfile"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
        input=DEV_CADDYFILE.read_text(encoding="utf-8"),
        timeout=30,
    )
    return json.loads(result.stdout)


def _entrypoint_result(
    environment: dict[str, str],
    secret_source: str | None = None,
    entrypoint_arguments: tuple[str, ...] = (),
    *,
    runtime_options: tuple[str, ...] = (),
) -> subprocess.CompletedProcess[str]:
    _require_docker_runtime()
    command = ["docker", "run", "--rm", *runtime_options]
    for name, value in environment.items():
        command.extend(("-e", f"{name}={value}"))
    command.extend(
        (
            "-v",
            f"{ROOT / 'deploy/compose/caddy/entrypoint.sh'}:/run/vonk-runtime-assets/caddy/entrypoint.sh:ro",
            "-v",
            "/etc/hostname:/run/secrets/controller-server-certificate:ro",
            "-v",
            "/etc/hostname:/run/secrets/controller-server-key:ro",
            "-v",
            "/etc/hostname:/run/secrets/agent-client-ca:ro",
        )
    )
    if secret_source is not None:
        command.extend(("-v", f"{secret_source}:/run/secrets/agent-proxy-auth:ro"))
    command.extend(
        (
            DEV_CADDY_IMAGE,
            "/bin/sh",
            "/run/vonk-runtime-assets/caddy/entrypoint.sh",
        )
    )
    command.extend(entrypoint_arguments)
    return subprocess.run(
        command, capture_output=True, text=True, timeout=10, check=False
    )


def _settings_result(
    rendered: dict, tmp_path: Path
) -> subprocess.CompletedProcess[str]:
    """Load the real Controller settings from the rendered API environment."""
    secrets = tmp_path / "secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    for name, value in {
        "database-url": "postgresql://control:pw@postgres/control\n",
        "agent-proxy-auth": "A" * 30 + "_-\r\n",
    }.items():
        (secrets / name).write_text(value)
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("VONK_")
    } | {
        name: str(value)
        for name, value in rendered["services"]["control-api"]["environment"].items()
    }
    return subprocess.run(
        [
            # A fresh interpreter from the synced control environment: the
            # settings are read from this process environment only.
            sys.executable,
            "-c",
            (
                "import sys; from pathlib import Path; "
                "import vonk_control.settings as module; "
                "module.SECRETS_ROOT = Path(sys.argv[1]); "
                "settings = module.Settings.from_env_and_secrets(); "
                "print(settings.agent_proxy_auth.decode('ascii')); "
                "print(settings.management_cidrs); "
                "print(settings.direct_fabric_cidrs); "
                "print(settings.agent_enrollment_origin)"
            ),
            str(secrets),
        ],
        capture_output=True,
        text=True,
        env=environment,
        timeout=30,
        check=False,
    )


def test_development_image_compose_enables_local_ca_agent_settings(
    tmp_path: Path,
) -> None:
    rendered = _rendered("compose.yaml")
    services = rendered["services"]
    api = services["control-api"]
    caddy = services["caddy"]

    result = _settings_result(rendered, tmp_path / "settings")
    assert result.returncode == 0, result.stderr
    proxy_auth, management, direct_fabric, enrollment = result.stdout.splitlines()
    assert proxy_auth == "A" * 30 + "_-"
    assert management == "10.0.0.0/24"
    assert direct_fabric == "192.168.100.0/24,192.168.101.0/24"
    assert enrollment == "https://enroll.control.test.example:8443"

    assert api["environment"]["VONK_NAS_LAN_IP"] == "10.0.0.2"
    assert set(caddy["networks"]) == {
        "agent-proxy",
        "ingress",
        "litellm-edge",
        "tailnet-web-edge",
    }
    assert set(api["networks"]) == {
        "agent-proxy",
        "application",
        "data",
    }
    assert set(services["litellm"]["networks"]) == {
        "cluster-egress",
        "litellm-data",
        "litellm-edge",
        "litellm-metrics",
    }
    assert services["litellm"].get("ports") in (None, [])
    # Caddy starts after its Caddyfile is staged, never waits for the Controller.
    assert set(caddy["depends_on"]) == {"runtime-init"}


def test_agent_bootstrap_uses_the_normalized_public_ca() -> None:
    rendered = _rendered()
    api = rendered["services"]["control-api"]
    staged = {
        secret["source"]
        for secret in rendered["services"]["runtime-init"].get("secrets", [])
    }

    assert "controller-ca" in staged
    assert any(
        volume["target"] == "/run/vonk-normalized-secrets" and volume["read_only"]
        for volume in api["volumes"]
    )
    assert "agent-intermediate-key" not in staged
    # runtime-init renews the served leaf, but the API reads only its
    # certificate: the key it stages there is root-only (test_runtime_init).
    assert {
        (volume["source"], volume["target"], volume.get("read_only"))
        for volume in api["volumes"]
        if volume["source"] == "controller-tls"
    } == {("controller-tls", "/run/vonk-controller-tls", True)}


def test_development_caddy_health_listener_is_exact_and_loopback_only() -> None:
    adapted = _adapted_development_caddy()
    health = _server_on_port(adapted, 8082)

    assert health["listen"] == ["127.0.0.1:8082"]
    assert health["routes"] == [
        {
            "match": [{"host": ["127.0.0.1"]}],
            "handle": [
                {
                    "handler": "subroute",
                    "routes": [
                        {
                            "handle": [
                                {
                                    "handler": "subroute",
                                    "routes": [
                                        {
                                            "handle": [
                                                {
                                                    "handler": "static_response",
                                                    "status_code": 200,
                                                }
                                            ]
                                        }
                                    ],
                                }
                            ],
                            "match": [{"path": ["/healthz"]}],
                        },
                        {
                            "handle": [
                                {"handler": "static_response", "status_code": 404}
                            ]
                        },
                    ],
                }
            ],
            "terminal": True,
        }
    ]
    assert "tls_connection_policies" not in health
    serialized = json.dumps(health, sort_keys=True)
    assert "reverse_proxy" not in serialized
    assert "control-api:8000" not in serialized
    assert "/agent/" not in serialized

    listeners = {
        listener
        for server in adapted["apps"]["http"]["servers"].values()
        for listener in server.get("listen", [])
    }
    assert "127.0.0.1:8082" in listeners
    assert ":2019" not in listeners
    assert "0.0.0.0:2019" not in listeners
    assert "[::]:2019" not in listeners


def test_agent_release_relay_is_read_only_and_path_scoped() -> None:
    adapted = _adapted_caddy(_environment())
    relay = _server_on_port(adapted, 8084)
    serialized = json.dumps(relay, sort_keys=True)

    assert relay["listen"] == [":8084"]
    assert '"method": ["GET"]' in serialized
    assert "/artifacts/dev/current.manifest" in serialized
    assert "/artifacts/stable/current.manifest" in serialized
    assert "vonk-forge-agent.deb.host.sig" in serialized
    assert "install.vonkforge.ai:443" in serialized
    assert '"status_code": 404' in serialized
    assert "control-api:8000" not in serialized


def test_agent_package_relay_matches_only_digest_bound_package_documents() -> None:
    adapted = _adapted_caddy(_environment())
    relay = _server_on_port(adapted, 8084)
    package_route = next(
        route
        for route in _routes_with_handlers(relay["routes"])
        if any("path_regexp" in matcher for matcher in route.get("match", []))
    )
    matcher = next(
        matcher["path_regexp"]["pattern"]
        for matcher in package_route.get("match", [])
        if "path_regexp" in matcher
    )
    assert re.fullmatch(
        matcher,
        "/artifacts/dev/agent-builds/" + "a" * 64 + "/" + "b" * 64 + "/package.json",
    )
    for denied in (
        "/artifacts/dev/agent-builds/" + "a" * 63 + "/" + "b" * 64 + "/package.json",
        "/artifacts/dev/agent-builds/" + "a" * 64 + "/" + "b" * 63 + "/package.json",
        "/artifacts/test/agent-builds/" + "a" * 64 + "/" + "b" * 64 + "/package.json",
        "/artifacts/dev/agent-builds/" + "a" * 64 + "/" + "b" * 64 + "/other.json",
        "/artifacts/dev/agent-builds/"
        + "a" * 64
        + "/"
        + "b" * 64
        + "/package.json/extra",
    ):
        assert re.fullmatch(matcher, denied) is None
    assert package_route["match"][0]["method"] == ["GET"]
    assert "install.vonkforge.ai:443" in json.dumps(package_route)


def test_development_browser_edge_accepts_only_the_canonical_tailscale_service_host() -> (
    None
):
    adapted = _adapted_development_caddy()
    browser = _server_on_port(adapted, 8080)

    assert browser["listen"] == [":8080"]
    routes = _routes_with_handlers(browser["routes"])
    trusted = next(
        route
        for route in routes
        if route.get("match") == [{"host": ["vonk-forge.tailnet.test.ts.net"]}]
    )
    trusted_routes = trusted["handle"][0]["routes"]
    trusted_serialized = json.dumps(trusted_routes, sort_keys=True)

    for header in (
        "Strict-Transport-Security",
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
    ):
        assert header in trusted_serialized
    for path, status in (
        ("/agent/*", 404),
        ("/internal/*", 404),
    ):
        route = next(
            candidate
            for candidate in routes
            if candidate.get("match") == [{"path": [path]}]
        )
        assert f'"status_code": {status}' in json.dumps(route, sort_keys=True)
    repository_authority = next(
        route
        for route in routes
        if route.get("match")
        == [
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
    )
    assert '"status_code": 403' in json.dumps(repository_authority, sort_keys=True)
    assert "litellm:4000" in trusted_serialized
    assert "control-api:8000" in trusted_serialized

    _assert_browser_sanitizer_precedes_each_upstream(trusted_routes)

    rejected = next(
        route
        for route in routes
        if "match" not in route and '"status_code": 421' in json.dumps(route)
    )
    assert '"status_code": 421' in json.dumps(rejected)


def test_production_browser_edge_accepts_only_control_hostname_and_fails_closed() -> (
    None
):
    environment = _environment()
    source = (ROOT / "deploy/compose/Caddyfile").read_text(encoding="utf-8")
    assert "@canonical_browser_host host {$VONK_CONTROL_HOSTNAME}" in source
    assert "respond 421" in source

    adapted = _adapted_caddy(environment)
    browser = _server_on_port(adapted, 8080)
    routes = _routes_with_handlers(browser["routes"])
    trusted = next(
        route
        for route in routes
        if route.get("match") == [{"host": [environment["VONK_CONTROL_HOSTNAME"]]}]
    )
    trusted_routes = trusted["handle"][0]["routes"]
    trusted_serialized = json.dumps(trusted_routes, sort_keys=True)

    assert "control-api:8000" in trusted_serialized
    assert "litellm:4000" in trusted_serialized
    trusted_adapter_routes = _routes_with_handlers(trusted_routes)
    for path in ("/agent/*", "/internal/*"):
        denied = next(
            route
            for route in trusted_adapter_routes
            if route.get("match") == [{"path": [path]}]
        )
        assert '"status_code": 404' in json.dumps(denied, sort_keys=True)
    repository_authority = next(
        route
        for route in trusted_adapter_routes
        if route.get("match")
        == [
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
    )
    assert '"status_code": 403' in json.dumps(repository_authority, sort_keys=True)
    _assert_browser_sanitizer_precedes_each_upstream(trusted_routes)

    rejected = next(
        route
        for route in routes
        if "match" not in route and '"status_code": 421' in json.dumps(route)
    )
    assert '"status_code": 421' in json.dumps(rejected)


def _caddy_matches(match: list[dict] | None, method: str, path: str) -> bool:
    """Whether a Caddy matcher list (any set; every key of a set) admits a request."""

    def admits(matcher: dict) -> bool:
        return all(
            (key == "method" and method in value)
            or (key == "path" and any(fnmatchcase(path, item) for item in value))
            or (key == "not" and not any(admits(inner) for inner in value))
            for key, value in matcher.items()
        )

    return match is None or any(admits(matcher) for matcher in match)


def _edge_body_bound(site: object, method: str, path: str) -> int | None:
    """The tightest Caddy body bound a request meets on ``site`` (None: unbounded)."""

    bounds = [
        route["max_size"]
        for route in _request_body_routes(site)
        if _caddy_matches(route["match"], method, path)
    ]
    return min(bounds, default=None)


_UUID = str(uuid4())
#: The largest inference body the browser edge must admit: the largest audio
#: upload a recipe's audio_transcription api document may declare (the contract's
#: constant, 256 MiB). A 180 MB media upload as a base64 data URI is 240 MB, under
#: it too. LiteLLM sets no limit itself.
_INFERENCE_BODY_BYTES = MAX_AUDIO_FILE_BYTES


def _caddy_snippet(name: str) -> str:
    text = DEV_CADDYFILE.read_text(encoding="utf-8")
    match = re.search(rf"^\({name}\) \{{\n.*?^\}}\n", text, re.DOTALL | re.MULTILINE)
    assert match is not None, f"missing Caddyfile snippet ({name})"
    return match.group(0)


def _caddy_snippet_paths(name: str) -> tuple[str, ...]:
    paths: list[str] = []
    for line in _caddy_snippet(name).splitlines()[1:-1]:
        stripped = line.strip()
        if stripped.startswith("path "):
            paths.extend(stripped.split()[1:])
    assert paths, f"no path entries in Caddyfile snippet ({name})"
    return tuple(paths)


#: The inference POST paths served by LiteLLM, owned once in the Caddyfile.
_INFERENCE_POSTS = _caddy_snippet_paths("litellm_inference_post_paths")
#: App video and image job POSTs that share the 256 MiB edge bound.
_APP_JOB_POSTS = _caddy_snippet_paths("app_job_post_paths")
#: Each request the Controller bounds, on the edge site that carries it, with the
#: Controller's own maximum. The large-body paths are proven against the
#: Controller's route patterns, so the sample is the route the boundary bounds.
_CONTROLLER_BODY_BOUNDS = {
    "agent": (
        ("PUT", f"/agent/recipe-builds/{_UUID}/image", MAX_RECIPE_IMAGE_BYTES),
        (
            "PUT",
            f"/agent/recipe-jobs/{_UUID}/outputs/{'a' * 64}",
            MAX_ARTIFACT_OUTPUT_UPLOAD_BYTES,
        ),
        ("POST", "/agent/telemetry", MAX_TELEMETRY_REPORT_BYTES),
        ("POST", "/agent/heartbeat", MAX_CONTROL_DOCUMENT_BYTES),
        ("PUT", f"/agent/recipe-jobs/{_UUID}/state", MAX_CONTROL_DOCUMENT_BYTES),
    ),
    "enrollment": (("POST", "/agent/enroll", MAX_CONTROL_DOCUMENT_BYTES),),
    "browser": (
        (
            "PUT",
            f"/api/artifact-jobs/{_UUID}/inputs/image.png",
            MAX_ARTIFACT_INPUT_UPLOAD_BYTES,
        ),
        ("POST", "/api/fleet-profiles", MAX_CONTROL_DOCUMENT_BYTES),
        ("POST", "/v1/audio/voices", MAX_VOICE_REQUEST_BYTES),
        *(("POST", path, _INFERENCE_BODY_BYTES) for path in _INFERENCE_POSTS),
    ),
}


def test_controller_upload_patterns_name_the_sampled_routes() -> None:
    assert _RECIPE_IMAGE_UPLOAD.fullmatch(_CONTROLLER_BODY_BOUNDS["agent"][0][1])
    assert _ARTIFACT_OUTPUT_UPLOAD.fullmatch(_CONTROLLER_BODY_BOUNDS["agent"][1][1])
    assert _ARTIFACT_INPUT_UPLOAD.fullmatch(_CONTROLLER_BODY_BOUNDS["browser"][0][1])


def test_every_edge_admits_each_body_the_controller_accepts_and_no_more() -> None:
    """Live regression (2026-10-16): a recipe job's .glb output got a bare 413.

    The agent site bounded every body but the recipe image to 1 MB, while the
    Controller and the agent accept a 1 GiB job output; the edge refused the
    upload before the Controller saw it. Each bound is now at least the
    Controller's own for that route, and an ordinary request is held to the
    Controller's document bound, never widened by a large route.
    """

    environments = (
        (
            _adapted_development_caddy(),
            {
                "agent": "agents.test.example",
                "enrollment": "enroll.test.example",
                "browser": "vonk-forge.tailnet.test.ts.net",
            },
        ),
        (
            _adapted_caddy(_environment()),
            {
                "agent": "agents.control.test.example",
                "enrollment": "enroll.control.test.example",
                "browser": _environment()["VONK_CONTROL_HOSTNAME"],
            },
        ),
    )
    for adapted, hosts in environments:
        sites = {
            name: next(
                route
                for route in _routes_with_handlers(
                    _server_on_port(adapted, 8080 if name == "browser" else 8443)[
                        "routes"
                    ]
                )
                if route.get("match") == [{"host": [host]}]
            )
            for name, host in hosts.items()
        }
        for name, requests in _CONTROLLER_BODY_BOUNDS.items():
            for method, path, controller_bound in requests:
                edge_bound = _edge_body_bound(sites[name], method, path)
                assert edge_bound is not None, (name, method, path)
                assert edge_bound >= controller_bound, (name, method, path)
                if controller_bound == MAX_CONTROL_DOCUMENT_BYTES:
                    assert edge_bound == MAX_CONTROL_DOCUMENT_BYTES, (name, path)
            # A 2 MiB chat body (an image) passes; any other path, and a GET of
            # an inference path, still meets the 1 MiB default.
            browser = sites["browser"]
            two_mib = 2 * 1024 * 1024
            chat_bound = _edge_body_bound(browser, "POST", "/v1/chat/completions")
            assert chat_bound is not None
            assert chat_bound >= two_mib
            # The transcription bound is exactly the contract's largest upload:
            # that many bytes pass and one more is refused at the edge.
            assert (
                _edge_body_bound(browser, "POST", "/v1/audio/transcriptions")
                == MAX_AUDIO_FILE_BYTES
            )
            assert (
                _edge_body_bound(browser, "POST", "/v1/audio/voices")
                == MAX_VOICE_REQUEST_BYTES
            )
            for method, path in (
                # Speech takes JSON text and the model list takes none: both
                # keep the document bound.
                ("POST", "/v1/audio/speech"),
                ("GET", "/v1/models"),
                ("GET", "/v1/audio/voices"),
                ("GET", "/v1/audio/transcriptions"),
                ("POST", "/v1/chat/completions/extra"),
                ("GET", "/v1/chat/completions"),
                ("POST", "/litellm/chat/completions"),
                ("POST", "/api/fleet-profiles"),
            ):
                assert (
                    _edge_body_bound(browser, method, path)
                    == MAX_CONTROL_DOCUMENT_BYTES
                ), (method, path)


def test_caddy_adapts_three_sni_boundaries_for_admin_enrollment_and_mtls_agents() -> (
    None
):
    environment = _environment()
    rendered_caddy = _rendered("compose.yaml")["services"]["caddy"]
    caddy_environment = rendered_caddy["environment"]
    # The entrypoint derives the other SNI names from this one hostname.
    assert caddy_environment == {
        "VONK_CONTROL_HOSTNAME": environment["VONK_CONTROL_HOSTNAME"],
    }
    adapted = _adapted_caddy(
        caddy_environment | {"VONK_AGENT_PROXY_AUTH": "test-proxy-secret"}
    )
    tailnet_server = _server_on_port(adapted, 8080)
    backend_server = _server_on_port(adapted, 8443)

    def site(host: str) -> dict:
        return next(
            route
            for route in backend_server["routes"]
            if route.get("match") == [{"host": [host]}]
        )

    control_site = next(
        route
        for route in _routes_with_handlers(tailnet_server["routes"])
        if route.get("match")
        == [{"host": [caddy_environment["VONK_CONTROL_HOSTNAME"]]}]
    )
    control_routes = control_site["handle"][0]["routes"]
    denied = next(
        index
        for index, route in enumerate(control_routes)
        if route.get("match") == [{"path": ["/agent/*"]}]
    )
    fallback = next(
        index
        for index, route in enumerate(control_routes)
        if "match" not in route
        and "control-api:8000" in json.dumps(route, sort_keys=True)
    )
    assert denied < fallback

    enrollment_routes = site("enroll.control.test.example")["handle"][0]["routes"]
    enrollment_proxies = [
        route
        for route in enrollment_routes
        if "control-api:8000" in json.dumps(route, sort_keys=True)
    ]
    assert {
        json.dumps(route["match"], sort_keys=True) for route in enrollment_proxies
    } == {
        json.dumps(
            [{"method": ["GET"], "path": ["/agent/bootstrap"]}],
            sort_keys=True,
        ),
        json.dumps(
            [{"method": ["POST"], "path": ["/agent/enroll", "/agent/renew/expired"]}],
            sort_keys=True,
        ),
    }
    assert any(
        route.get("handle") == [{"handler": "static_response", "status_code": 404}]
        for route in enrollment_routes
    )

    agent_site = site("agents.control.test.example")
    client_auth = next(
        policy["client_authentication"]
        for policy in backend_server["tls_connection_policies"]
        if "agents.control.test.example" in policy.get("match", {}).get("sni", [])
    )
    assert client_auth["mode"] == "require_and_verify"
    assert client_auth["ca"] == {
        "provider": "file",
        "pem_files": ["/run/secrets/agent-client-ca"],
    }
    agent_routes = agent_site["handle"][0]["routes"]
    agent_proxy = next(
        route
        for route in agent_routes
        if "control-api:8000" in json.dumps(route, sort_keys=True)
    )
    agent_handlers = agent_proxy["handle"][0]["routes"][0]["handle"]
    sanitizer_index = next(
        index
        for index, handler in enumerate(agent_handlers)
        if handler.get("handler") == "headers"
    )
    proxy_index = next(
        index
        for index, handler in enumerate(agent_handlers)
        if handler.get("handler") == "reverse_proxy"
    )
    assert sanitizer_index < proxy_index
    assert agent_handlers[sanitizer_index]["request"]["delete"] == ["X-Vonk-Agent-*"]
    request_headers = agent_handlers[proxy_index]["headers"]["request"]
    assert "delete" not in request_headers
    replacements = {key.lower(): value for key, value in request_headers["set"].items()}
    assert replacements == {
        "x-vonk-agent-node": ["{vonk_agent_node}"],
        "x-vonk-agent-serial": ["{http.request.tls.client.serial}"],
        "x-vonk-agent-fingerprint": ["{http.request.tls.client.fingerprint}"],
        "x-vonk-agent-verified": ["1"],
        "x-vonk-agent-proxy-auth": ["test-proxy-secret"],
        "x-vonk-agent-source": ["{http.request.remote.host}"],
    }
    assert any(
        route.get("match")
        == [
            {
                "not": [{"path": ["/agent/enroll", "/agent/renew/expired"]}],
                "path": ["/agent/*"],
            }
        ]
        for route in agent_routes
    )
    mappings = []

    def collect_maps(value: object) -> None:
        if isinstance(value, dict):
            if value.get("handler") == "map":
                mappings.append(value)
            for child in value.values():
                collect_maps(child)
        elif isinstance(value, list):
            for child in value:
                collect_maps(child)

    collect_maps(adapted)
    assert mappings == [
        {
            "handler": "map",
            "source": "{http.request.tls.client.subject}",
            "destinations": ["{vonk_agent_node}"],
            "defaults": [""],
            "mappings": [
                {"input_regexp": "^CN=(spk_[0-9a-f]{32})$", "outputs": ["${1}"]}
            ],
        }
    ]


def test_tailnet_and_node_backend_routes_are_on_separate_listeners() -> None:
    environment = _environment()
    adapted = _adapted_caddy(environment)

    tailnet = json.dumps(_server_on_port(adapted, 8080), sort_keys=True)
    backend = json.dumps(_server_on_port(adapted, 8443), sort_keys=True)

    assert "control-api:8000" in tailnet
    assert "litellm:4000" in tailnet
    for hostname in (
        "enroll.control.test.example",
        "agents.control.test.example",
    ):
        assert hostname not in tailnet

    assert "enroll.control.test.example" in backend
    assert "agents.control.test.example" in backend
    # Lab mode also serves the browser surface on the LAN HTTPS listener.
    # Secure remote browser traffic still enters through the separate tailnet
    # listener above; node-only agent routes remain on 8443.
    assert "control.test.example" in backend
    assert "litellm:4000" not in backend


def test_caddy_activation_route_is_exposed_only_on_verified_mtls_agent_sni() -> None:
    caddy_environment = _rendered("compose.yaml")["services"]["caddy"]["environment"]
    adapted = _adapted_caddy(
        caddy_environment | {"VONK_AGENT_PROXY_AUTH": "test-proxy-secret"}
    )
    tailnet_server = _server_on_port(adapted, 8080)
    backend_server = _server_on_port(adapted, 8443)
    activation_path = "/agent/renew/activate"

    def site(host: str) -> dict:
        return next(
            route
            for route in backend_server["routes"]
            if route.get("match") == [{"host": [host]}]
        )

    agent_policy = next(
        policy
        for policy in backend_server["tls_connection_policies"]
        if "agents.control.test.example" in policy.get("match", {}).get("sni", [])
    )
    assert agent_policy["client_authentication"]["mode"] == "require_and_verify"

    agent_routes = site("agents.control.test.example")["handle"][0]["routes"]
    agent_proxy = next(
        route
        for route in agent_routes
        if "control-api:8000" in json.dumps(route, sort_keys=True)
    )
    agent_path_pattern = agent_proxy["match"][0]["path"][0]
    assert fnmatchcase(activation_path, agent_path_pattern)

    enrollment_routes = site("enroll.control.test.example")["handle"][0]["routes"]
    enrollment_proxy = next(
        route
        for route in enrollment_routes
        if "control-api:8000" in json.dumps(route, sort_keys=True)
    )
    assert not fnmatchcase(activation_path, enrollment_proxy["match"][0]["path"][0])

    control_site = next(
        route
        for route in _routes_with_handlers(tailnet_server["routes"])
        if route.get("match")
        == [{"host": [caddy_environment["VONK_CONTROL_HOSTNAME"]]}]
    )
    control_routes = control_site["handle"][0]["routes"]
    control_denial = next(
        route
        for route in control_routes
        if fnmatchcase(
            activation_path,
            route.get("match", [{}])[0].get("path", [""])[0],
        )
    )
    assert '"handler": "static_response"' in json.dumps(control_denial, sort_keys=True)
    assert '"status_code": 404' in json.dumps(control_denial, sort_keys=True)


def test_caddy_requires_a_valid_control_hostname_and_proxy_auth(
    tmp_path: Path,
) -> None:
    missing = _environment()
    missing.pop("VONK_CONTROL_HOSTNAME")
    absent = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(ROOT / "deploy/compose/compose.yaml"),
            "config",
            "--quiet",
        ],
        capture_output=True,
        text=True,
        env=missing,
        check=False,
    )
    assert absent.returncode != 0
    assert "VONK_CONTROL_HOSTNAME" in absent.stderr

    valid = {"VONK_CONTROL_HOSTNAME": "control.test.example"}
    short_secret = tmp_path / "agent-proxy-auth"
    short_secret.write_text("short-secret")
    # (environment, secret source, expected stderr). Each case is an
    # independent one-shot container, so they run concurrently.
    cases = [
        ({"VONK_CONTROL_HOSTNAME": "control test.example"}, None, "invalid"),
        ({"VONK_CONTROL_HOSTNAME": "-control.test.example"}, None, "invalid"),
        (valid, None, "proxy authentication secret"),
        (valid, "/dev/null", "proxy authentication secret"),
        (valid, str(short_secret), "base64url-like"),
    ]
    with ThreadPoolExecutor(max_workers=len(cases)) as pool:
        results = list(
            pool.map(lambda case: _entrypoint_result(case[0], case[1]), cases)
        )
    for (environment, secret_source, expected), result in zip(
        cases, results, strict=True
    ):
        assert result.returncode != 0, (environment, secret_source)
        assert expected in result.stderr, (environment, secret_source, result.stderr)


def test_caddy_proxy_auth_is_one_canonical_base64url_like_line(tmp_path: Path) -> None:
    environment = {"VONK_CONTROL_HOSTNAME": "Control.Test.Example."}
    token = "A" * 30 + "_-"
    valid_secret = tmp_path / "valid-agent-proxy-auth"
    valid_secret.write_bytes(token.encode("ascii") + b"\r\n")
    result = _entrypoint_result(
        environment,
        str(valid_secret),
        (
            "/bin/sh",
            "-c",
            (
                'printf "%s %s %s %s %s" "$VONK_AGENT_PROXY_AUTH" '
                '"$VONK_CONTROL_HOSTNAME" "$VONK_AGENT_ENROLL_HOSTNAME" '
                '"$VONK_AGENT_HOSTNAME" "$VONK_LITELLM_HOSTNAME"'
            ),
        ),
    )
    assert result.returncode == 0, result.stderr
    # One normalized control hostname names every SNI boundary; the LiteLLM
    # UI origin is a sibling name, so it can also be a Tailscale Service.
    assert result.stdout.split() == [
        token,
        "control.test.example",
        "enroll.control.test.example",
        "agents.control.test.example",
        "control-litellm.test.example",
    ]

    invalid_values = (
        b"a" * 31 + b"\n",
        b"a" * 32 + b" ",
        b"a" * 16 + b"!" + b"a" * 16,
        b"a" * 16 + b"\n" + b"a" * 16,
        b"a" * 16 + b"\x00" + b"a" * 16,
    )
    for index, value in enumerate(invalid_values):
        invalid_secret = tmp_path / f"invalid-agent-proxy-auth-{index}"
        invalid_secret.write_bytes(value)
        result = _entrypoint_result(environment, str(invalid_secret))
        assert result.returncode != 0
        assert "base64url-like" in result.stderr


def test_caddy_entrypoint_reads_owner_protected_secrets_with_deployed_capabilities() -> (
    None
):
    # Break caught: cap_drop ALL removed secret-read authority, restarting the
    # installed Caddy container even though its listener uses a high port.
    # A Docker volume preserves real Linux ownership; macOS bind mounts may
    # project their owner as container root and hide this permission failure.
    _require_docker_runtime()
    volume = f"vonk-caddy-secret-regression-{uuid4().hex}"
    subprocess.run(
        ["docker", "volume", "create", volume], check=True, capture_output=True
    )
    try:
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "-v",
                f"{volume}:/secrets",
                "--entrypoint",
                "/bin/sh",
                DEV_CADDY_IMAGE,
                "-c",
                (
                    "touch /secrets/controller-server-certificate /secrets/controller-server-key /secrets/agent-client-ca; "
                    'printf "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\\n" > /secrets/agent-proxy-auth; '
                    "chmod 600 /secrets/agent-proxy-auth; chown 10001:10001 /secrets/agent-proxy-auth"
                ),
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        service = _rendered()["services"]["caddy"]
        options = [
            "--read-only",
            "--network",
            "none",
            "-v",
            f"{volume}:/run/secrets:ro",
        ]
        for option, field in (
            ("--cap-drop", "cap_drop"),
            ("--cap-add", "cap_add"),
            ("--security-opt", "security_opt"),
        ):
            for value in service.get(field, []):
                options.extend((option, value))
        result = _entrypoint_result(
            {"VONK_CONTROL_HOSTNAME": "control.test.example"},
            entrypoint_arguments=(
                "/bin/sh",
                "-c",
                'test "${#VONK_AGENT_PROXY_AUTH}" -eq 32',
            ),
            runtime_options=tuple(options),
        )
        assert result.returncode == 0, result.stderr
        # The exact original hardening boundary fails with these same bytes.
        without_read_authority = [
            "--read-only",
            "--network",
            "none",
            "-v",
            f"{volume}:/run/secrets:ro",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
        ]
        refused = _entrypoint_result(
            {"VONK_CONTROL_HOSTNAME": "control.test.example"},
            entrypoint_arguments=("/bin/true",),
            runtime_options=tuple(without_read_authority),
        )
        assert refused.returncode != 0
        assert "Permission denied" in refused.stderr
    finally:
        subprocess.run(
            ["docker", "volume", "rm", volume], check=True, capture_output=True
        )


def test_control_api_has_no_repository_or_git_runtime_mounts() -> None:
    rendered = _rendered()
    api = rendered["services"]["control-api"]
    assert "group_add" not in api
    assert all(
        "/repository" not in json.dumps(volume) for volume in api.get("volumes", [])
    )
    assert "VONK_REPOSITORY_PATH" not in api.get("environment", {})
    assert "VONK_GIT_SIGNING_KEY_FILE" not in api.get("environment", {})


def _stored_file_snippet() -> str:
    text = (ROOT / "deploy/compose/Caddyfile").read_text()
    match = re.search(
        r"^\(stored_file_from_controller\) \{\n.*?^\}\n", text, re.DOTALL | re.MULTILINE
    )
    assert match is not None
    return match.group(0)


@pytest.mark.slow(30)
def test_caddy_serves_the_file_the_controller_names_and_nothing_else(
    tmp_path: Path,
) -> None:
    """The real snippet in front of a stub Controller and a real object store.

    Catches: a client-visible internal header, Caddy's own ETag replacing the
    Controller's, a path outside the two content-addressed layouts, and ranges
    that are not honoured.
    """

    _require_docker_runtime()
    digest = "ab" + "0" * 62
    payload = bytes(range(256)) * 16
    objects = tmp_path / "state"
    (objects / "model-cache/objects/ab").mkdir(parents=True)
    (objects / "model-cache/objects/ab" / digest).write_bytes(payload)
    (objects / "secret").write_bytes(b"controller state")
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        "{\n\tadmin off\n\tauto_https off\n}\n"
        + _stored_file_snippet()
        + ":8080 {\n\treverse_proxy 127.0.0.1:9000 {\n\t\timport stored_file_from_controller\n\t}\n}\n"
        # Stub Controller: it names whatever the request's ?file= asks for.
        + ":9000 {\n\t@denied query denied=1\n\thandle @denied {\n\t\trespond 403\n\t}\n"
        '\thandle {\n\t\theader X-Vonk-File {query.file}\n\t\theader ETag "\\"sha256:controller\\""\n'
        "\t\theader Cache-Control no-store\n\t\trespond 200\n\t}\n}\n"
    )
    container = f"vonk-stored-file-{os.getpid()}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container,
            "-p",
            "127.0.0.1::8080",
            "-v",
            f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            "-v",
            f"{objects}:/srv/state:ro",
            DEV_CADDY_IMAGE,
        ],
        check=True,
        capture_output=True,
    )
    try:
        port = int(
            subprocess.run(
                ["docker", "port", container, "8080/tcp"],
                check=True,
                capture_output=True,
                text=True,
            )
            .stdout.splitlines()[0]
            .rsplit(":", 1)[1]
        )

        class BufferedResponse(http.client.HTTPResponse):
            body: bytes

        def get(query: str, **headers: str) -> BufferedResponse:
            for _ in range(50):
                try:
                    connection = http.client.HTTPConnection(
                        "127.0.0.1", port, timeout=5
                    )
                    connection.response_class = BufferedResponse
                    connection.request("GET", "/x?" + query, headers=headers)
                    response = connection.getresponse()
                    assert isinstance(response, BufferedResponse)
                    response.body = response.read()
                    return response
                except (ConnectionError, http.client.RemoteDisconnected):
                    time.sleep(0.1)
            raise AssertionError("caddy did not start")

        stored = f"file=model-cache/objects/ab/{digest}"
        ranged = get(stored, Range="bytes=10-19", **{"If-Range": '"sha256:controller"'})
        assert ranged.status == 206
        assert ranged.body == payload[10:20]
        assert ranged.getheader("Content-Range") == f"bytes 10-19/{len(payload)}"
        # The Controller's identity for the object, not the file server's.
        assert ranged.getheader("ETag") == '"sha256:controller"'
        assert ranged.getheader("X-Vonk-File") is None
        assert get(stored).body == payload
        for refused in (
            "file=secret",
            "file=model-cache/objects/ab/../../../secret",
            f"file=%2E%2E/{digest}",
            f"file=model-cache/objects/cd/{digest}",
        ):
            response = get(refused)
            assert response.status == 404, refused
            assert response.getheader("X-Vonk-File") is None
        assert get("denied=1").status == 403
    finally:
        subprocess.run(
            ["docker", "rm", "-f", container], capture_output=True, check=False
        )


def _runtime_image_store_snippet() -> str:
    text = (ROOT / "deploy/compose/Caddyfile").read_text()
    match = re.search(
        r"^\(runtime_image_store\) \{\n.*?^\}\n", text, re.DOTALL | re.MULTILINE
    )
    assert match is not None
    return match.group(0)


def _oci_layout(store: Path) -> tuple[str, str]:
    """A one-layer arm64 runtime image, written as the Controller stores it."""

    def blob(payload: bytes) -> str:
        digest = hashlib.sha256(payload).hexdigest()
        (store / "blobs/sha256").mkdir(parents=True, exist_ok=True)
        (store / "blobs/sha256" / digest).write_bytes(payload)
        return digest

    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as layer:
        content = b"vonk runtime layer\n"
        member = tarfile.TarInfo("vonk.txt")
        member.size = len(content)
        layer.addfile(member, io.BytesIO(content))
    diff_id = hashlib.sha256(raw.getvalue()).hexdigest()
    compressed = gzip.compress(raw.getvalue(), mtime=0)
    layer_digest = blob(compressed)
    config = json.dumps(
        {
            "architecture": "arm64",
            "os": "linux",
            "config": {
                "User": "10001:10001",
                "Labels": {"ai.vonkforge.runtime-interface": "v1"},
            },
            "rootfs": {"type": "layers", "diff_ids": [f"sha256:{diff_id}"]},
        },
        sort_keys=True,
    ).encode()
    config_digest = blob(config)
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": f"sha256:{config_digest}",
                "size": len(config),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": f"sha256:{layer_digest}",
                    "size": len(compressed),
                }
            ],
        },
        sort_keys=True,
    ).encode()
    return blob(manifest), config_digest


@pytest.mark.slow(60)
def test_docker_pulls_a_pinned_runtime_image_from_the_digest_only_store(
    tmp_path: Path,
) -> None:
    """The real store routes in front of an OCI layout, pulled by Docker.

    Catches: a manifest served with a type Docker rejects, a missing
    Docker-Content-Digest, a route that exposes anything but digest reads,
    and a request without an agent identity reaching the store.
    """

    _require_docker_runtime()
    state = tmp_path / "state"
    store = state / "agent-artifacts/image-cache/oci"
    manifest, config = _oci_layout(store)
    (state / "agent-artifacts/image-cache/secret").write_bytes(b"controller state")
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        "{\n\tadmin off\n\tauto_https off\n}\n"
        + _runtime_image_store_snippet()
        # The agent site maps the verified mTLS subject; here the listener on
        # 8080 is an identified agent and 8081 is not.
        + ':8080 {\n\tmap {host} {vonk_agent_node} {\n\t\tdefault "spk_'
        + "0" * 32
        + '"\n\t}\n\timport runtime_image_store\n\trespond 404\n}\n'
        + ':8081 {\n\tmap {host} {vonk_agent_node} {\n\t\tdefault ""\n\t}\n'
        + "\timport runtime_image_store\n\trespond 404\n}\n"
    )
    container = f"vonk-image-store-{os.getpid()}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container,
            "-p",
            "127.0.0.1::8080",
            "-p",
            "127.0.0.1::8081",
            "-v",
            f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            "-v",
            f"{state}:/srv/state:ro",
            DEV_CADDY_IMAGE,
        ],
        check=True,
        capture_output=True,
    )

    def port(inner: int) -> int:
        return int(
            subprocess.run(
                ["docker", "port", container, f"{inner}/tcp"],
                check=True,
                capture_output=True,
                text=True,
            )
            .stdout.splitlines()[0]
            .rsplit(":", 1)[1]
        )

    def request(listener: int, method: str, path: str) -> http.client.HTTPResponse:
        for _ in range(50):
            try:
                connection = http.client.HTTPConnection(
                    "127.0.0.1", listener, timeout=5
                )
                connection.request(method, path)
                response = connection.getresponse()
                response.body = response.read()  # type: ignore[attr-defined]
                return response
            except (ConnectionError, http.client.RemoteDisconnected):
                time.sleep(0.1)
        raise AssertionError("caddy did not start")

    reference = f"127.0.0.1:{port(8080)}/vonk/runtime@sha256:{manifest}"
    try:
        identified, anonymous = port(8080), port(8081)
        head = request(
            identified, "HEAD", f"/v2/vonk/runtime/manifests/sha256:{manifest}"
        )
        assert head.status == 200
        assert head.getheader("Docker-Content-Digest") == f"sha256:{manifest}"
        assert head.getheader("Content-Type") == (
            "application/vnd.oci.image.manifest.v1+json"
        )
        for refused in (
            "/v2/_catalog",
            "/v2/vonk/runtime/manifests/latest",
            "/v2/vonk/runtime/tags/list",
            f"/v2/vonk/runtime/blobs/sha256:{'f' * 64}",
            "/v2/vonk/runtime/blobs/sha256:../secret",
        ):
            assert request(identified, "GET", refused).status == 404, refused
        assert request(identified, "PUT", "/v2/").status == 404
        for path in (
            "/v2/",
            f"/v2/vonk/runtime/manifests/sha256:{manifest}",
            f"/v2/vonk/runtime/blobs/sha256:{config}",
        ):
            assert request(anonymous, "GET", path).status == 404, path

        subprocess.run(
            ["docker", "pull", "--quiet", "--platform", "linux/arm64", reference],
            check=True,
            capture_output=True,
            timeout=120,
        )
        inspected = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", reference],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert inspected in {f"sha256:{config}", f"sha256:{manifest}"}, (
            inspected,
            config,
            manifest,
        )
    finally:
        subprocess.run(
            ["docker", "image", "rm", reference], capture_output=True, check=False
        )
        subprocess.run(
            ["docker", "rm", "-f", container], capture_output=True, check=False
        )


@pytest.mark.needs_docker
@pytest.mark.slow(30)
def test_edge_body_limit_errors_are_distinct_from_proxied_controller_limits(tmp_path):
    """Inject Caddy's handler error; never relabel an upstream 413 as edge."""

    text = DEV_CADDYFILE.read_text()
    snippets = []
    for name in ("edge_headers", "body_limit_errors"):
        match = re.search(
            rf"^\({name}\) \{{\n.*?^\}}\n", text, re.DOTALL | re.MULTILINE
        )
        assert match is not None
        snippets.append(match.group(0))
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        "{\n admin off\n auto_https off\n}\n"
        + "\n".join(snippets)
        + ":8080 {\n import body_limit_errors\n"
        + " handle /edge {\n error 413\n }\n"
        + " reverse_proxy 127.0.0.1:8081\n}\n"
        + ":8081 {\n header X-Vonk-Error-Code "
        + ControllerErrorCode.REQUEST_TOO_LARGE
        + "\n respond 413\n}\n"
    )
    container = f"vonk-body-limit-{uuid4().hex[:12]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container,
            "-p",
            "127.0.0.1::8080",
            "-v",
            f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            DEV_CADDY_IMAGE,
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    try:
        port = int(
            subprocess.run(
                ["docker", "port", container, "8080/tcp"],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            .stdout.strip()
            .rsplit(":", 1)[1]
        )
        deadline = time.monotonic() + 10
        for path, expected in (
            ("/edge", ControllerErrorCode.EDGE_BODY_LIMIT),
            ("/controller", ControllerErrorCode.REQUEST_TOO_LARGE),
        ):
            while True:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    connection.request("PUT", path, body=b"output")
                    response = connection.getresponse()
                    body = response.read()
                    assert response.status == 413
                    assert response.getheader("X-Vonk-Error-Code") == expected
                    if path == "/edge":
                        assert body == b"edge body limit"
                    break
                except (ConnectionError, http.client.RemoteDisconnected):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
                finally:
                    connection.close()
    finally:
        subprocess.run(
            ["docker", "stop", container], check=True, capture_output=True, timeout=10
        )


@pytest.mark.needs_docker
@pytest.mark.slow(30)
def test_only_the_controller_pages_carry_the_controller_page_policy(tmp_path):
    """The browser host's own routes get the SPA policy; LiteLLM's never do."""

    text = DEV_CADDYFILE.read_text()
    blocks = []
    for name in (
        "edge_headers",
        "edge_guards",
        "litellm_inference_post_paths",
        "app_job_post_paths",
        "app_voice_paths",
        "app_model_list_paths",
        "browser_edge_guards",
        "litellm_large_body_gate",
        "browser_proxy_headers",
        "controller_page_policy",
        "litellm_restart_503",
        "litellm_upstream",
        "litellm_browser_routes",
        "browser_control_proxy",
    ):
        match = re.search(
            rf"^\({name}\) \{{\n.*?^\}}\n", text, re.DOTALL | re.MULTILINE
        )
        assert match is not None
        blocks.append(match.group(0))
    browser = re.search(r"^:8080 \{\n.*?^\}\n", text, re.DOTALL | re.MULTILINE)
    assert browser is not None
    blocks.append(browser.group(0))
    # Stand-ins for both upstreams; the Controller one sets its own policy,
    # which the edge must replace rather than merge with.
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        "{\n admin off\n auto_https off\n}\n"
        + "\n".join(blocks)
        + ":8000 {\n header Content-Security-Policy upstream\n respond 200\n}\n"
        + ":4000 {\n respond 200\n}\n"
    )
    container = f"vonk-page-policy-{uuid4().hex[:12]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container,
            "--add-host",
            "control-api:127.0.0.1",
            "--add-host",
            "litellm:127.0.0.1",
            "-e",
            "VONK_CONTROL_HOSTNAME=control.test.example",
            "-p",
            "127.0.0.1::8080",
            "-v",
            f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            DEV_CADDY_IMAGE,
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    try:
        port = int(
            subprocess.run(
                ["docker", "port", container, "8080/tcp"],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            .stdout.strip()
            .rsplit(":", 1)[1]
        )
        deadline = time.monotonic() + 10

        def headers(path: str) -> http.client.HTTPResponse:
            while True:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    connection.request(
                        "GET", path, headers={"Host": "control.test.example"}
                    )
                    response = connection.getresponse()
                    response.read()
                    assert response.status == 200
                    return response
                except (ConnectionError, http.client.RemoteDisconnected):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
                finally:
                    connection.close()

        for path in ("/", "/fleet", "/api/auth/session"):
            response = headers(path)
            policies = response.headers.get_all("Content-Security-Policy") or []
            assert len(policies) == 1
            directives = {
                part.strip().split(" ", 1)[0]: part.strip()
                for part in policies[0].split(";")
            }
            assert directives["default-src"] == "default-src 'self'"
            assert directives["frame-ancestors"] == "frame-ancestors 'none'"
            assert directives["object-src"] == "object-src 'none'"
            assert "'unsafe-inline'" not in policies[0]
            assert "'unsafe-eval'" not in policies[0]
            assert "camera=()" in response.getheader("Permissions-Policy", "")
            assert "microphone=()" in response.getheader("Permissions-Policy", "")
        for path in ("/v1/models", "/litellm/ui/"):
            response = headers(path)
            assert response.getheader("Permissions-Policy") is None
            for policy in response.headers.get_all("Content-Security-Policy") or []:
                assert "default-src" not in policy
    finally:
        subprocess.run(
            ["docker", "stop", container], check=True, capture_output=True, timeout=10
        )


@pytest.mark.needs_docker
@pytest.mark.slow(30)
def test_a_large_inference_body_waits_for_a_key_litellm_accepts(tmp_path: Path) -> None:
    """The real gate snippet in front of a stub LiteLLM.

    Catches: a large or unsized body reaching LiteLLM without a key it accepts
    (LiteLLM reads the body before its own key check), a key check that sends
    the body, another method or a browser cookie, a key header other than
    Authorization that is not passed, and an ordinary small body that pays
    the extra round trip.
    """

    # Every path the edge admits a large body on is gated, on the real site.
    browser = _server_on_port(_adapted_caddy(_environment()), 8080)
    large = {
        path
        for route in _request_body_routes(browser)
        if route["max_size"] == _INFERENCE_BODY_BYTES
        for matcher in route["match"]
        for path in matcher["path"]
    }
    gated = {
        path
        for route in _routes_with_handlers(browser)
        if any(
            handler.get("rewrite", {}).get("uri") == "/v1/models?"
            for handler in route["handle"]
        )
        for matcher in route["match"]
        for path in matcher["path"]
    }
    app_job_posts = set(_APP_JOB_POSTS)
    native_public_posts = {
        "/v1" + route.value.removeprefix("/vllm") for route in NATIVE_INFERENCE_ROUTES
    }
    assert native_public_posts <= set(_INFERENCE_POSTS)
    assert app_job_posts <= large
    assert large - app_job_posts == gated == set(_INFERENCE_POSTS)

    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        "{\n admin off\n auto_https off\n}\n"
        + _caddy_snippet("litellm_inference_post_paths")
        + _caddy_snippet("litellm_large_body_gate")
        + ":8080 {\n route {\n  import litellm_large_body_gate 127.0.0.1:9000\n"
        + "  reverse_proxy 127.0.0.1:9000\n }\n}\n"
        # Stub LiteLLM: the key check passes only as a bodyless GET with a
        # known key; any other request is the real route and says so.
        + ":9000 {\n @key_check {\n  method GET\n  path /v1/models\n"
        + "  not header Content-Length *\n  not header Transfer-Encoding *\n"
        + "  not header Cookie *\n }\n"
        + ' @known {\n  header Authorization "Bearer known"\n }\n'
        + " @known_anthropic {\n  header x-api-key known\n }\n"
        + " handle @key_check {\n  handle @known {\n   respond 200\n  }\n"
        + "  handle @known_anthropic {\n   respond 200\n  }\n  respond 401\n }\n"
        + " handle /v1/models {\n  respond 400\n }\n"
        + " handle {\n  header X-Stub-Route reached\n  respond 200\n }\n}\n"
    )
    container = f"vonk-body-gate-{uuid4().hex[:12]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container,
            "-p",
            "127.0.0.1::8080",
            "-v",
            f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            DEV_CADDY_IMAGE,
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    try:
        port = int(
            subprocess.run(
                ["docker", "port", container, "8080/tcp"],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            .stdout.splitlines()[0]
            .rsplit(":", 1)[1]
        )

        def declared_unsent(path: str) -> bytes:
            # A declared 256 MiB body that is never sent, from inside the
            # container (the host port forwarder holds a reply to a request
            # whose body is still owed). The server sends 100 Continue only
            # once a handler reads the body, so a final answer with none
            # means not one byte of it was read.
            request = (
                f"POST {path} HTTP/1.1\\r\\nHost: gate\\r\\n"
                "Content-Length: 268435456\\r\\nExpect: 100-continue\\r\\n\\r\\n"
            )
            deadline = time.monotonic() + 10
            while True:
                answer = subprocess.run(
                    [
                        "docker",
                        "exec",
                        container,
                        "sh",
                        "-c",
                        f'printf "{request}" | timeout 5 nc 127.0.0.1 8080',
                    ],
                    capture_output=True,
                    timeout=15,
                    check=False,
                ).stdout
                if answer or time.monotonic() >= deadline:
                    return answer
                time.sleep(0.1)

        def post(
            path: str, headers: dict[str, str], body: bytes
        ) -> tuple[int, str | None]:
            deadline = time.monotonic() + 10
            while True:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    # Chunked: no declared length, so the gate applies.
                    connection.request(
                        "POST",
                        path,
                        body=iter([body]),
                        headers=headers,
                        encode_chunked=True,
                    )
                    response = connection.getresponse()
                    response.read()
                    return response.status, response.getheader("X-Stub-Route")
                except (ConnectionError, http.client.RemoteDisconnected):
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
                finally:
                    connection.close()

        for path in _INFERENCE_POSTS:
            assert declared_unsent(path).startswith(b"HTTP/1.1 401 "), path
            assert post(path, {}, b"{}") == (401, None), path
            assert post(path, {"Authorization": "Bearer guess"}, b"{}") == (
                401,
                None,
            ), path
            assert post(path, {"Authorization": "Bearer known"}, b"{}") == (
                200,
                "reached",
            ), path
        assert post("/v1/messages", {"x-api-key": "known"}, b"{}") == (200, "reached")
        # Controller browser cookies never reach the key check.
        assert post(
            "/v1/chat/completions",
            {"Authorization": "Bearer known", "Cookie": "vonk_session=s; vonk_csrf=c"},
            b"{}",
        ) == (200, "reached")
        # A small declared body goes straight to LiteLLM's own key check.
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("POST", "/v1/chat/completions", body=b"{}")
            response = connection.getresponse()
            response.read()
            assert (response.status, response.getheader("X-Stub-Route")) == (
                200,
                "reached",
            )
        finally:
            connection.close()
    finally:
        subprocess.run(
            ["docker", "stop", container], check=True, capture_output=True, timeout=10
        )


def _self_signed_pem(hostnames: tuple[str, ...]) -> tuple[bytes, bytes]:
    key = ed25519.Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostnames[0])])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(host) for host in hostnames]),
            False,
        )
        .sign(key, algorithm=None)
    )
    return (
        certificate.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


@pytest.mark.needs_docker
@pytest.mark.slow(30)
def test_litellm_ui_has_its_own_origin_and_never_sees_controller_cookies(
    tmp_path: Path,
) -> None:
    """The real Caddyfile in front of stub LiteLLM and Controller upstreams.

    Catches: the LiteLLM UI still executing on the Controller's origin (no
    sandbox), a Cookie header reaching LiteLLM from either host, and a LiteLLM
    host that does not serve the UI or that falls through to the Controller.
    """
    _require_docker_runtime()
    control, litellm = "control.test.example", "control-litellm.test.example"
    certificate, key = _self_signed_pem((control, litellm))
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    (secrets_dir / "controller-server-certificate").write_bytes(certificate)
    (secrets_dir / "controller-server-key").write_bytes(key)
    (secrets_dir / "agent-client-ca").write_bytes(certificate)
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        (ROOT / "deploy/compose/Caddyfile").read_text(encoding="utf-8")
        # Stub LiteLLM: echoes the Cookie it received and sets its own CSP.
        + ":4000 {\n\theader Content-Security-Policy \"default-src 'self'\"\n"
        '\trespond "cookie=[{http.request.header.Cookie}] uri={http.request.uri}" 200\n}\n'
        + ':8000 {\n\trespond "controller" 200\n}\n',
        encoding="utf-8",
    )
    for path in (*secrets_dir.iterdir(), caddyfile):
        path.chmod(0o644)
    container = f"vonk-litellm-origin-{os.getpid()}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container,
            "-p",
            "127.0.0.1::8080",
            "--add-host",
            "litellm:127.0.0.1",
            "--add-host",
            "control-api:127.0.0.1",
            "-e",
            f"VONK_CONTROL_HOSTNAME={control}",
            "-e",
            f"VONK_LITELLM_HOSTNAME={litellm}",
            "-e",
            "VONK_AGENT_PROXY_AUTH=test-proxy-secret",
            "-v",
            f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            "-v",
            f"{secrets_dir}:/run/secrets:ro",
            DEV_CADDY_IMAGE,
        ],
        check=True,
        capture_output=True,
    )
    try:
        port = int(
            subprocess.run(
                ["docker", "port", container, "8080/tcp"],
                check=True,
                capture_output=True,
                text=True,
            )
            .stdout.splitlines()[0]
            .rsplit(":", 1)[1]
        )

        def request(
            method: str, host: str, path: str
        ) -> tuple[int, dict[str, str], str]:
            for _ in range(50):
                try:
                    connection = http.client.HTTPConnection(
                        "127.0.0.1", port, timeout=5
                    )
                    connection.request(
                        method,
                        path,
                        body=b"{}" if method == "POST" else None,
                        headers={
                            "Host": host,
                            "Cookie": "__Host-vonk_session=s; vonk_csrf=c",
                        },
                    )
                    response = connection.getresponse()
                    body = response.read().decode()
                    headers = {k.lower(): v for k, v in response.getheaders()}
                    return response.status, headers, body
                except (ConnectionError, http.client.RemoteDisconnected):
                    time.sleep(0.1)
            raise AssertionError("caddy did not start")

        status, headers, body = request("GET", litellm, "/litellm/ui/")
        assert (status, body) == (200, "cookie=[] uri=/ui/")
        # On its own origin the UI keeps LiteLLM's own policy and can run.
        assert headers["content-security-policy"] == "default-src 'self'"
        status, headers, _ = request("GET", litellm, "/")
        assert (status, headers["location"]) == (302, "/litellm/ui/")
        assert request("GET", litellm, "/api/fleet")[0] == 404
        assert request("POST", litellm, "/litellm/config/update")[0] == 403
        assert request("GET", litellm, "/litellm/metrics")[0] == 404

        for method, path, uri in (
            ("GET", "/litellm/ui/", "/ui/"),
            ("POST", "/v1/chat/completions", "/v1/chat/completions"),
        ):
            status, headers, body = request(method, control, path)
            assert (status, body) == (200, f"cookie=[] uri={uri}")
            assert headers["content-security-policy"] == "sandbox"
        status, headers, body = request("GET", control, "/api/fleet")
        assert (status, body) == (200, "controller")
        # The Controller's own routes carry its page policy, never the sandbox.
        assert headers["content-security-policy"].startswith("default-src 'self'")
    finally:
        subprocess.run(
            ["docker", "rm", "-f", container], capture_output=True, check=False
        )

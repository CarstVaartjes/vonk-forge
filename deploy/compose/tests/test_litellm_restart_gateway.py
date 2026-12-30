"""Caddy's typed 503 answer during a LiteLLM route-generation restart gap."""

from __future__ import annotations

import http.client
import json
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import pytest

from deploy.compose.tests.test_agent_ingress import (
    DEV_CADDY_IMAGE,
    ROOT,
    _adapted_caddy,
    _environment,
    _require_docker_runtime,
    _self_signed_pem,
    _server_on_port,
)

CADDYFILE = ROOT / "deploy/compose/Caddyfile"
RESTART_ERROR = {
    "error": {
        "message": "model gateway restarting",
        "type": "service_unavailable",
        "code": "503",
    }
}


@pytest.mark.needs_docker
def test_caddyfile_adapts_restart_503_on_inference_edges_only() -> None:
    adapted = _adapted_caddy(_environment())

    for port in (8080, 8081):
        errors = json.dumps(_server_on_port(adapted, port)["errors"])
        assert '"Retry-After": ["5"]' in errors
        assert '"status_code": 503' in errors
        assert "model gateway restarting" in errors
        assert "/v1/models" in errors
        assert "/v1/images/*" in errors
        assert "/v1/videos" in errors
        assert "/v1/jobs" in errors

    relay = _server_on_port(adapted, 8087)
    assert "errors" not in relay
    assert "model gateway restarting" not in json.dumps(relay)


@pytest.mark.needs_docker
@pytest.mark.slow(30)
def test_restart_gap_answers_503_retry_after_for_litellm_inference_only(
    tmp_path: Path,
) -> None:
    """The real Caddyfile in front of a closed LiteLLM port.

    Catches: a bare 502 gap, a missing Retry-After, or relabeling Controller
    routes, LiteLLM's admin relay, or its UI errors as an inference restart.
    """

    _require_docker_runtime()
    control, litellm = "control.test.example", "control-litellm.test.example"
    certificate, key = _self_signed_pem((control, litellm))
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "controller-server-certificate").write_bytes(certificate)
    (secrets / "controller-server-key").write_bytes(key)
    (secrets / "agent-client-ca").write_bytes(certificate)
    for path in secrets.iterdir():
        path.chmod(0o644)
    container = f"vonk-litellm-restart-{uuid4().hex[:12]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container,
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
            "-p",
            "127.0.0.1::8080",
            "-p",
            "127.0.0.1::8081",
            "-p",
            "127.0.0.1::8087",
            "-v",
            f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
            "-v",
            f"{secrets}:/run/secrets:ro",
            DEV_CADDY_IMAGE,
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    try:
        ports = {
            port: int(
                subprocess.run(
                    ["docker", "port", container, f"{port}/tcp"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                .stdout.splitlines()[0]
                .rsplit(":", 1)[1]
            )
            for port in (8080, 8081, 8087)
        }

        def request(
            port: int,
            method: str,
            path: str,
            *,
            host: str | None = None,
        ) -> tuple[int, dict[str, str], bytes]:
            connection = http.client.HTTPConnection(
                "127.0.0.1", ports[port], timeout=10
            )
            headers = {"Content-Type": "application/json"}
            if host is not None:
                headers["Host"] = host
            try:
                connection.request(
                    method,
                    path,
                    body=b"{}" if method == "POST" else None,
                    headers=headers,
                )
                response = connection.getresponse()
                return (
                    response.status,
                    {key.lower(): value for key, value in response.getheaders()},
                    response.read(),
                )
            finally:
                connection.close()

        deadline = time.monotonic() + 15
        while True:
            try:
                status, _, _ = request(8080, "GET", "/healthz", host=control)
                if status == 200:
                    break
            except (ConnectionError, http.client.RemoteDisconnected):
                pass
            if time.monotonic() >= deadline:
                raise AssertionError("Caddy never answered its health path")
            time.sleep(0.1)

        for port in (8080, 8081):
            for path in ("/v1/chat/completions", "/v1/systemone", "/v1/detect"):
                status, headers, body = request(
                    port,
                    "POST",
                    path,
                    host=control if port == 8080 else None,
                )
                assert status == 503, (port, path)
                assert headers["retry-after"] == "5"
                assert headers["content-type"] == "application/json"
                assert headers["cache-control"] == "no-store"
                assert json.loads(body) == RESTART_ERROR

        for port, method, path, host in (
            (8080, "GET", "/v1/models", control),
            (8081, "GET", "/v1/models", None),
            (8080, "POST", "/v1/images/generations", control),
            (8081, "POST", "/v1/videos", None),
            (8080, "POST", "/v1/jobs", control),
            (8081, "POST", "/v1/jobs", None),
            (8080, "GET", "/api/auth/session", control),
            (8080, "GET", "/litellm/ui/", control),
            (8087, "GET", "/key/list", None),
        ):
            status, headers, body = request(port, method, path, host=host)
            assert status == 502, (port, method, path)
            assert "retry-after" not in headers, (port, method, path)
            assert RESTART_ERROR["error"]["message"].encode() not in body
    finally:
        subprocess.run(
            ["docker", "rm", "-f", container],
            capture_output=True,
            check=False,
            timeout=30,
        )

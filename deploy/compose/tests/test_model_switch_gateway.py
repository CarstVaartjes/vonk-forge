"""The gateway's in-flight model-switch 503 and its Retry-After header."""

from __future__ import annotations

import http.client
import json
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from deploy.compose.tests.test_agent_ingress import (
    DEV_CADDY_IMAGE,
    _adapted_caddy,
    _environment,
    _require_docker_runtime,
    _server_on_port,
)
from vonk_control.gateway.litellm import (
    MODEL_SWITCHING_API_BASE,
    MODEL_SWITCHING_RETRY_AFTER_SECONDS,
)

ROOT = Path(__file__).resolve().parents[3]
CADDYFILE = ROOT / "deploy/compose/Caddyfile"


def _snippet(name: str) -> str:
    text = CADDYFILE.read_text(encoding="utf-8")
    match = re.search(rf"^\({name}\) \{{\n.*?^\}}\n", text, re.DOTALL | re.MULTILINE)
    assert match is not None, f"missing Caddyfile snippet ({name})"
    return match.group(0)


@pytest.mark.needs_docker
def test_caddyfile_serves_the_model_switch_answer_only_on_the_internal_edge() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    assert urlsplit(MODEL_SWITCHING_API_BASE).path in text
    assert f"header Retry-After {MODEL_SWITCHING_RETRY_AFTER_SECONDS}" in _snippet(
        "litellm_switching_503"
    )
    assert f"header Retry-After {MODEL_SWITCHING_RETRY_AFTER_SECONDS}" in _snippet(
        "litellm_upstream"
    )
    assert (
        "import litellm_switching_503"
        in text.split(":8081 {", 1)[1].split("\nhttp", 1)[0]
    )

    adapted = _adapted_caddy(_environment())
    internal = json.dumps(_server_on_port(adapted, 8081))
    browser = json.dumps(_server_on_port(adapted, 8080))
    relay = json.dumps(_server_on_port(adapted, 8087))
    assert "model-switching" in internal
    assert "Retry-After" in internal
    assert "model-switching" not in browser
    assert "model-switching" not in relay


@pytest.mark.needs_docker
@pytest.mark.slow(30)
def test_switching_503_and_retry_after_are_not_added_to_other_answers() -> None:
    """Catches either changing every 503 or dropping the switching Retry-After."""

    _require_docker_runtime()
    caddyfile = _snippet("litellm_switching_503") + _snippet("litellm_upstream")
    caddyfile += (
        "{\n admin off\n auto_https off\n}\n"
        ":8080 {\n"
        "\t@with path /with\n"
        "\thandle @with {\n\t\timport litellm_upstream\n\t}\n"
        "\t@without path /without\n"
        "\thandle @without {\n\t\timport litellm_upstream\n\t}\n"
        "\t@same-wait path /same-wait\n"
        "\thandle @same-wait {\n\t\timport litellm_upstream\n\t}\n"
        "\t@ok path /ok\n"
        "\thandle @ok {\n\t\timport litellm_upstream\n\t}\n"
        "\timport litellm_switching_503\n"
        "\trespond 404\n"
        "}\n"
    )
    stem = f"vonk-switch-gateway-{uuid4().hex[:12]}"
    network = stem + "-net"
    upstream = stem + "-upstream"
    gateway = stem + "-gateway"
    caddyfile_path = Path(f"/tmp/{stem}.Caddyfile")
    upstreamfile_path = Path(f"/tmp/{stem}-upstream.Caddyfile")
    caddyfile_path.write_text(caddyfile, encoding="utf-8")
    upstreamfile_path.write_text(
        "{\n admin off\n auto_https off\n}\n"
        ":4000 {\n"
        "\t@with path /with\n"
        "\thandle @with {\n"
        "\t\theader llm_provider-retry-after 5\n"
        "\t\theader llm_provider-x-vonk-model-switching 1\n"
        "\t\theader Content-Type application/json\n"
        '\t\trespond `{"error":{"message":"model route switch in progress"}}` 503\n'
        "\t}\n"
        "\t@without path /without\n"
        "\thandle @without {\n"
        "\t\theader Content-Type application/json\n"
        '\t\trespond `{"error":{"message":"other upstream failure"}}` 503\n'
        "\t}\n"
        "\t@same-wait path /same-wait\n"
        "\thandle @same-wait {\n"
        "\t\theader llm_provider-retry-after 5\n"
        "\t\theader Content-Type application/json\n"
        '\t\trespond `{"error":{"message":"upstream busy"}}` 503\n'
        "\t}\n"
        "\t@ok path /ok\n"
        "\thandle @ok {\n"
        "\t\theader Content-Type application/json\n"
        '\t\trespond `{"ok":true}` 200\n'
        "\t}\n"
        "\trespond 404\n"
        "}\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["docker", "network", "create", network],
        check=True,
        capture_output=True,
        timeout=30,
    )
    try:
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                upstream,
                "--network",
                network,
                "--network-alias",
                "litellm",
                "-v",
                f"{upstreamfile_path}:/etc/caddy/Caddyfile:ro",
                DEV_CADDY_IMAGE,
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                gateway,
                "--network",
                network,
                "-p",
                "127.0.0.1::8080",
                "-v",
                f"{caddyfile_path}:/etc/caddy/Caddyfile:ro",
                DEV_CADDY_IMAGE,
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        port = int(
            subprocess.run(
                ["docker", "port", gateway, "8080/tcp"],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            .stdout.strip()
            .rsplit(":", 1)[1]
        )

        def request(path: str) -> tuple[int, dict[str, str], bytes]:
            deadline = time.monotonic() + 15
            while True:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                try:
                    try:
                        connection.request("POST", path, body=b"{}")
                        response = connection.getresponse()
                        headers = {
                            key.lower(): value for key, value in response.getheaders()
                        }
                        status = response.status
                        body = response.read()
                        if status != 502:
                            return status, headers, body
                    except (ConnectionError, http.client.RemoteDisconnected):
                        pass
                    if time.monotonic() >= deadline:
                        raise AssertionError(f"gateway never answered {path}")
                    time.sleep(0.1)
                finally:
                    connection.close()

        for path in (
            "/internal/model-switching/chat/completions",
            "/internal/model-switching",
        ):
            status, headers, body = request(path)
            assert status == 503
            assert headers["retry-after"] == str(MODEL_SWITCHING_RETRY_AFTER_SECONDS)
            assert headers["cache-control"] == "no-store"
            assert headers["x-vonk-model-switching"] == "1"
            assert json.loads(body)["error"]["code"] == "503"

        status, headers, body = request("/with")
        assert status == 503
        assert headers["retry-after"] == "5"
        assert headers["llm_provider-retry-after"] == "5"
        assert "llm_provider-x-vonk-model-switching" not in headers
        assert "x-vonk-model-switching" not in headers
        assert json.loads(body)["error"]["message"] == "model route switch in progress"

        status, headers, body = request("/without")
        assert status == 503
        assert "retry-after" not in headers
        assert "llm_provider-retry-after" not in headers
        assert json.loads(body)["error"]["message"] == "other upstream failure"

        # A non-switching upstream that itself sent Retry-After: 5 keeps the
        # gateway's old answer: no client Retry-After and no rewriting.
        status, headers, body = request("/same-wait")
        assert status == 503
        assert headers["llm_provider-retry-after"] == "5"
        assert "retry-after" not in headers

        status, headers, body = request("/ok")
        assert status == 200
        assert "retry-after" not in headers
        assert json.loads(body) == {"ok": True}
    finally:
        subprocess.run(
            ["docker", "rm", "-f", gateway, upstream],
            capture_output=True,
            check=False,
            timeout=30,
        )
        subprocess.run(
            ["docker", "network", "rm", network],
            capture_output=True,
            check=False,
            timeout=30,
        )
        caddyfile_path.unlink(missing_ok=True)
        upstreamfile_path.unlink(missing_ok=True)

"""The realtime WebSocket passes the inference edges unchanged.

The real Caddyfile's browser site (``:8080``) and internal edge (``:8081``)
run in front of a stand-in LiteLLM that speaks WebSocket. A client upgrades
``/v1/realtime`` on both, offers a browser's subprotocol key, and sends one
message larger than the 1 MiB body bound of an ordinary browser request.

Catches: an edge that refuses or downgrades the upgrade, drops the query or the
subprotocol key, forwards the browser cookie, or applies a body bound to the
upgraded stream.
"""

from __future__ import annotations

import http.client
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest
from websockets.http11 import Request
from websockets.sync.client import connect
from websockets.sync.server import ServerConnection, serve

from deploy.compose.tests.test_agent_ingress import (
    DEV_CADDY_IMAGE,
    DEV_CADDYFILE,
    _require_docker_runtime,
)

HOST = "control.test.example"
KEY_PROTOCOL = "openai-insecure-api-key.sk-edge-proof"
# Larger than the 1 MiB request_body bound of an ordinary browser request.
MESSAGE = "x" * (2 * 1024 * 1024)
_BLOCKS = (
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
    "litellm_switching_503",
    "litellm_restart_503",
    "litellm_upstream",
    "litellm_browser_routes",
    "browser_control_proxy",
)


def _caddyfile(litellm: str) -> str:
    """The real snippets and both inference sites, LiteLLM dialled at ``litellm``."""

    text = DEV_CADDYFILE.read_text(encoding="utf-8")
    blocks = []
    for name in _BLOCKS:
        match = re.search(
            rf"^\({name}\) \{{\n.*?^\}}\n", text, re.DOTALL | re.MULTILINE
        )
        assert match is not None
        blocks.append(match.group(0))
    for site in (":8080", ":8081"):
        match = re.search(rf"^{site} \{{\n.*?^\}}\n", text, re.DOTALL | re.MULTILINE)
        assert match is not None
        blocks.append(match.group(0))
    # The stand-in listens on an ephemeral host port; only the dial changes.
    return "{\n admin off\n auto_https off\n}\n" + "\n".join(blocks).replace(
        "litellm:4000", litellm
    )


def _published(container: str, port: int) -> int:
    output = subprocess.run(
        ["docker", "port", container, f"{port}/tcp"],
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout
    return int(output.splitlines()[0].rsplit(":", 1)[1])


def _wait_until_serving(port: int) -> None:
    """Both sites listen once the browser site answers its health path."""
    deadline = time.monotonic() + 10
    while True:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            connection.request("GET", "/healthz", headers={"Host": HOST})
            if connection.getresponse().status == 200:
                return
        except (OSError, http.client.HTTPException):
            if time.monotonic() >= deadline:
                raise
        finally:
            connection.close()
        time.sleep(0.1)


@pytest.mark.needs_docker
@pytest.mark.slow(30)
def test_both_inference_edges_pass_the_realtime_upgrade(tmp_path: Path) -> None:
    _require_docker_runtime()
    seen: list[Request] = []

    def echo(connection: ServerConnection) -> None:
        assert connection.request is not None
        seen.append(connection.request)
        for message in connection:
            connection.send(message)

    stand_in = serve(echo, "0.0.0.0", 0, subprotocols=["realtime"], max_size=None)  # type: ignore[list-item]
    threading.Thread(target=stand_in.serve_forever, daemon=True).start()
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(
        _caddyfile(f"litellm:{stand_in.socket.getsockname()[1]}"), encoding="utf-8"
    )
    container = f"vonk-realtime-edge-{uuid4().hex[:12]}"
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container,
            "--add-host",
            "litellm:host-gateway",
            "--add-host",
            "control-api:127.0.0.1",
            "-e",
            f"VONK_CONTROL_HOSTNAME={HOST}",
            "-p",
            "127.0.0.1::8080",
            "-p",
            "127.0.0.1::8081",
            "-v",
            f"{caddyfile}:/etc/caddy/Caddyfile:ro",
            DEV_CADDY_IMAGE,
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    try:
        _wait_until_serving(_published(container, 8080))
        for site in (8080, 8081):
            port = _published(container, site)
            seen.clear()
            client = connect(
                f"ws://{HOST}:{port}/v1/realtime?model=proof-realtime",
                sock=socket.create_connection(("127.0.0.1", port), timeout=5),
                subprotocols=["realtime", KEY_PROTOCOL],  # type: ignore[list-item]
                additional_headers={"Cookie": "vonk_session=browser"},
                max_size=None,
                open_timeout=5,
            )
            with client:
                assert client.subprotocol == "realtime"
                client.send(MESSAGE)
                assert client.recv(timeout=10) == MESSAGE
            [request] = seen
            assert request.path == "/v1/realtime?model=proof-realtime"
            assert KEY_PROTOCOL in request.headers["Sec-WebSocket-Protocol"]
            assert "Cookie" not in request.headers
    finally:
        subprocess.run(
            ["docker", "stop", container], check=True, capture_output=True, timeout=10
        )
        stand_in.shutdown()

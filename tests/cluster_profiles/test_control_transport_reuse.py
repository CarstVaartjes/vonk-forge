"""Real TLS keep-alive reuse and lifecycle teardown for ControlClient."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import ssl
import threading
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from cluster_profiles import cli
from cluster_profiles.control_client.errors import (
    ControlHTTPError,
    ControlUnauthorized,
)
from cluster_profiles.control_client.transfers import ControlClient
from cluster_profiles.control_transport import HTTPSSession
from cluster_profiles.controller_cli.selection import _read_concurrently
from control.tests.insert_collision_support import Rendezvous


@pytest.fixture
def keepalive_https_peer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A real TLS HTTP/1.1 keep-alive server that counts TCP/TLS handshakes."""

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                    x509.DNSName("localhost"),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "certificate.pem"
    key_path = tmp_path / "private.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    token = tmp_path / "token"
    token.write_text("private-test-token")
    token.chmod(0o600)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    state: dict[str, Any] = {
        "handshakes": 0,
        "calls": [],
        "closed": threading.Event(),
        "status_by_path": {},
        "response_by_path": {},
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self) -> None:
            try:
                super().handle()
            except BrokenPipeError, ConnectionResetError, ssl.SSLError:
                pass
            finally:
                state["closed"].set()

        def do_GET(self) -> None:
            state["calls"].append(("GET", self.path))
            self._reply()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            state["calls"].append(("POST", self.path))
            self._reply()

        def _reply(self) -> None:
            hook = state.get("on_request")
            if hook is not None:
                hook(self.path)
            status = state["status_by_path"].get(self.path, 200)
            override = state["response_by_path"].get(self.path)
            if override is not None:
                media_type, body = override
            else:
                media_type = "application/json"
                body = json.dumps({"ok": True, "path": self.path}).encode()
            self.send_response(status)
            self.send_header("Content-Type", media_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            pass

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)

    class Server(ThreadingHTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            state["handshakes"] += 1
            return context.wrap_socket(connection, server_side=True), address

    with Server(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"https://127.0.0.1:{server.server_port}"
        try:
            yield url, token, state
        finally:
            server.shutdown()
            thread.join(timeout=30)


def test_control_client_reuses_tls_connection_across_sequential_requests(
    keepalive_https_peer,
) -> None:
    """Sequential ControlClient requests share one runner, client, and TLS socket.

    Catches opening a fresh asyncio.Runner and httpx2.AsyncClient per request
    (issue #3270), which would pay a new TCP+TLS handshake on every call.
    """
    url, token, state = keepalive_https_peer
    state["status_by_path"]["/api/missing"] = 404

    with ControlClient(url, token) as client:
        assert client._session is not None
        assert client.request("GET", "/api/first") == {"ok": True, "path": "/api/first"}
        runner = client._session._runner
        http_client = client._session._client
        assert runner is not None
        assert http_client is not None
        loop = runner.get_loop()

        assert client.request("POST", "/api/second", {"item": 1}) == {
            "ok": True,
            "path": "/api/second",
        }
        with pytest.raises(ControlHTTPError):
            client.request("GET", "/api/missing", retry=False)
        assert client.request("GET", "/api/third") == {"ok": True, "path": "/api/third"}
        assert client.request("GET", "/api/fourth") == {
            "ok": True,
            "path": "/api/fourth",
        }

        assert client._session._runner is runner
        assert client._session._client is http_client
        assert state["handshakes"] == 1
        assert len(state["calls"]) == 5

    assert client._session.closed
    assert loop.is_closed()
    assert state["closed"].wait(5), "closing ControlClient did not close the TLS socket"


def test_control_client_recovers_after_unread_401_body(keepalive_https_peer) -> None:
    """An early response close (401 without body drain) must not poison the session."""

    url, token, state = keepalive_https_peer
    state["status_by_path"]["/api/denied"] = 401

    with ControlClient(url, token) as client:
        assert client._session is not None
        assert client.request("GET", "/api/first") == {"ok": True, "path": "/api/first"}
        runner = client._session._runner
        http_client = client._session._client

        with pytest.raises(ControlUnauthorized):
            client.request("GET", "/api/denied", retry=False)

        assert client.request("GET", "/api/after") == {"ok": True, "path": "/api/after"}
        assert client._session._runner is runner
        assert client._session._client is http_client
        assert len(state["calls"]) == 3


def test_https_session_rejects_requests_after_close(keepalive_https_peer) -> None:
    """Closing HTTPSSession releases its event loop and rejects further opens."""

    url, _token, _state = keepalive_https_peer
    with HTTPSSession() as session:
        request = urllib.request.Request(f"{url}/api/ping", method="GET")
        with session.open(request, timeout=5) as response:
            assert response.status == 200
            assert response.read(1024)
        assert session._runner is not None
        loop = session._runner.get_loop()

    assert session.closed
    assert loop.is_closed()
    with pytest.raises(ValueError):
        session.open(urllib.request.Request(f"{url}/api/ping", method="GET"), timeout=5)


def _observation_body(payload: dict[str, object], resource: str) -> bytes:
    raw = json.dumps(payload).encode()
    transfer_id = "11111111-1111-4111-8111-111111111111"
    records = [
        {"type": "start", "transfer_id": transfer_id, "resource": resource},
        {
            "type": "chunk",
            "transfer_id": transfer_id,
            "ordinal": 0,
            "data": base64.b64encode(raw).decode("ascii"),
        },
        {
            "type": "complete",
            "transfer_id": transfer_id,
            "chunks": 1,
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
        },
    ]
    return b"".join(json.dumps(record).encode() + b"\n" for record in records)


def test_cli_main_closes_owned_control_client(
    keepalive_https_peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cli.main closes the ControlClient it creates before returning."""

    url, token, state = keepalive_https_peer
    state["response_by_path"]["/api/fleet"] = (
        "application/x-vonk-observation+ndjson",
        _observation_body({"nodes": []}, "fleet"),
    )
    monkeypatch.setenv("VONK_CONTROL_URL", url)
    monkeypatch.setenv("VONK_CONTROL_TOKEN_FILE", str(token))

    output = StringIO()
    with redirect_stdout(output):
        code = cli.main(["--check-connection", "--json"])

    assert code == 0
    assert json.loads(output.getvalue())["connected"] is True
    assert state["handshakes"] == 1
    assert state["closed"].wait(5), "cli.main left the ControlClient TLS socket open"


def test_https_session_refreshes_client_when_tls_env_changes(
    keepalive_https_peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing SSL_CERT_FILE refreshes the pooled httpx2 client without dropping the runner."""

    url, _token, state = keepalive_https_peer
    trusted_ca = os.environ["SSL_CERT_FILE"]

    with HTTPSSession() as session:
        with session.open(
            urllib.request.Request(f"{url}/api/first", method="GET"), timeout=5
        ) as response:
            assert response.status == 200
            assert response.read(1024)
        runner = session._runner
        first_client = session._client
        assert runner is not None
        assert first_client is not None

        monkeypatch.delenv("SSL_CERT_FILE")
        with pytest.raises(urllib.error.URLError):
            session.open(
                urllib.request.Request(f"{url}/api/untrusted", method="GET"), timeout=5
            )
        untrusted_client = session._client
        assert untrusted_client is not None
        assert untrusted_client is not first_client
        assert session._runner is runner

        monkeypatch.setenv("SSL_CERT_FILE", trusted_ca)
        with session.open(
            urllib.request.Request(f"{url}/api/recovered", method="GET"), timeout=5
        ) as response:
            assert response.status == 200
            assert response.read(1024)
        assert session._client is not None
        assert session._client is not untrusted_client
        assert session._runner is runner
        assert len(state["calls"]) == 2


def test_https_session_recovers_after_keyboard_interrupt(
    keepalive_https_peer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subsequent request after KeyboardInterrupt replaces the interrupted runner and client."""

    url, _token, state = keepalive_https_peer

    with HTTPSSession() as session:
        with session.open(
            urllib.request.Request(f"{url}/api/before", method="GET"), timeout=5
        ) as response:
            assert response.status == 200
            assert response.read(1024)
        first_runner = session._runner
        first_client = session._client
        assert first_runner is not None
        assert first_client is not None
        first_loop = first_runner.get_loop()

        def interrupted(work):
            work.close()
            raise KeyboardInterrupt

        with monkeypatch.context() as scoped:
            scoped.setattr(first_runner, "run", interrupted)
            with pytest.raises(KeyboardInterrupt):
                session.open(
                    urllib.request.Request(f"{url}/api/interrupted", method="GET"),
                    timeout=5,
                )
        assert session._interrupted is True

        with session.open(
            urllib.request.Request(f"{url}/api/after", method="GET"), timeout=5
        ) as response:
            assert response.status == 200
            assert response.read(1024)
        assert session._interrupted is False
        assert session._runner is not None
        assert session._runner is not first_runner
        assert session._client is not None
        assert session._client is not first_client
        assert first_loop.is_closed()
        assert len(state["calls"]) == 2


def test_control_client_serves_concurrent_https_reads_and_cleans_up(
    keepalive_https_peer,
) -> None:
    """Concurrent HTTPS reads on one ControlClient succeed in flight and clean up.

    Catches sharing one asyncio.Runner across worker threads in _read_concurrently
    (profile add/remove, run, profile), which raises
    RuntimeError("This event loop is already running").
    """
    url, token, state = keepalive_https_peer
    concurrent_paths = {
        "/api/profile/90/definition",
        "/api/recipe/library",
        "/api/fleet",
    }
    barrier = Rendezvous(len(concurrent_paths), timeout=30)

    def hold_until_all_in_flight(path: str) -> None:
        if path in concurrent_paths:
            barrier.wait()

    state["response_by_path"]["/api/fleet"] = (
        "application/x-vonk-observation+ndjson",
        _observation_body({"nodes": []}, "fleet"),
    )
    state["on_request"] = hold_until_all_in_flight

    with ControlClient(url, token) as client:
        assert client._session is not None
        first, second, third = _read_concurrently(
            lambda: client.request("GET", "/api/profile/90/definition"),
            lambda: client.request("GET", "/api/recipe/library"),
            lambda: client.request("GET", "/api/fleet"),
        )
        assert first.get() == {"ok": True, "path": "/api/profile/90/definition"}
        assert second.get() == {"ok": True, "path": "/api/recipe/library"}
        assert third.get() == {"nodes": []}

        runner = client._session._runner
        http_client = client._session._client
        assert runner is not None
        assert http_client is not None
        loop = runner.get_loop()

        # Subsequent sequential requests continue reusing the pooled runner and client.
        assert client.request("POST", "/api/profile/90", {"revision": 1}) == {
            "ok": True,
            "path": "/api/profile/90",
        }
        assert client._session._runner is runner
        assert client._session._client is http_client

    assert client._session.closed
    assert loop.is_closed()
    assert state["closed"].wait(5), "closing ControlClient did not close the TLS socket"


def test_https_session_close_while_in_flight_defers_runner_teardown(
    keepalive_https_peer,
) -> None:
    """Closing a session while a worker holds its runner defers teardown until release.

    Catches Ctrl-C unwinding ControlClient.close() on the main thread while a
    daemon thread from _read_concurrently is still driving the pooled runner.
    """
    url, _token, state = keepalive_https_peer
    in_flight = threading.Event()
    release = threading.Event()

    def hold_request(path: str) -> None:
        if path == "/api/slow":
            in_flight.set()
            release.wait(30)

    state["on_request"] = hold_request

    session = HTTPSSession()
    worker_errors: list[BaseException] = []
    worker_payload: list[bytes] = []

    def worker() -> None:
        try:
            with session.open(
                urllib.request.Request(f"{url}/api/slow", method="GET"), timeout=10
            ) as response:
                worker_payload.append(response.read(1024))
        except BaseException as error:  # noqa: BLE001 -- test captures any worker failure
            worker_errors.append(error)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        assert in_flight.wait(10), "worker request never reached the server"
        runner = session._runner
        assert runner is not None
        loop = runner.get_loop()

        session.close()
        assert session.closed
        with pytest.raises(ValueError):
            session.open(
                urllib.request.Request(f"{url}/api/after-close", method="GET"),
                timeout=5,
            )
    finally:
        release.set()
        thread.join(timeout=10)

    assert not worker_errors
    assert worker_payload
    assert loop.is_closed()
    assert session._runner is None
    assert session._client is None

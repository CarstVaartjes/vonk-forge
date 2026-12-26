from __future__ import annotations

import base64
import hashlib
import io
import ipaddress
import json
import os
import runpy
import shutil
import socket
import ssl
import subprocess
import sys
import time
import zipfile
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from threading import Event, Thread
from typing import Any

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from jsonschema import Draft202012Validator
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from cluster_profiles import cli, cli_update, runtime_identity
from cluster_profiles.control_client.errors import (
    ControlNotConfigured,
    ControlUnauthorized,
)
from cluster_profiles.control_client.transfers import ControlClient
from cluster_profiles.runtime_identity import (
    contract_fingerprint,
    verified_wheel_identity,
)
from control.tests.consumer_outcomes import not_adopted
from control.tests.token_support import TokenCodec
from tools import cli_dependencies
from vonk_control import api as api_module
from vonk_control import build_identity
from vonk_control.api.application import create_app
from vonk_control.auth import Actor
from vonk_control.model_primitives import Base
from vonk_control.observation import platform as platform_observation
from vonk_control.observation.platform import PlatformObservation, PlatformObserver
from vonk_control.observation.transfer import OBSERVATION_MEDIA_TYPE
from vonk_control.security.browser_auth import BrowserAuthService
from vonk_control.worker import loop as worker_module
from vonk_control.worker.liveness import WorkerHeartbeatRecorder


def _control_schema():
    return json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "src/cluster_profiles/schemas/control-openapi.json"
        ).read_text()
    )


def _compatibility_schema():
    return json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "src/cluster_profiles/schemas/cli-update-contract.schema.json"
        ).read_text()
    )


def _controller_observation() -> dict[str, object]:
    return {
        "observed_at": "2026-10-07T00:00:00Z",
        "compatibility_schema_sha256": contract_fingerprint(_compatibility_schema()),
        "api": {
            "source_sha": "a" * 40,
            "control_contract_sha256": contract_fingerprint(_control_schema()),
        },
        "expected_worker_contract_sha256": "d" * 64,
        "worker_count": 1,
        "worker_membership_sha256": "e" * 64,
        "worker_source_sha": "f" * 40,
        "worker_contract_sha256": "d" * 64,
        "worker_compatibility": "compatible",
        "worker_issue": None,
    }


@pytest.fixture(autouse=True)
def isolated_update_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VONK_CLI_UPDATE_CHANNEL", raising=False)


def test_update_download_identifies_product_without_following_redirects() -> None:
    requests: list[str] = []

    class ReleaseHost(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            if not self.headers.get("User-Agent", "").startswith("vonkctl/"):
                self.send_response(403)
            elif self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/unexpected")
            else:
                self.send_response(200)
            self.end_headers()
            self.wfile.write(b"release")

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), ReleaseHost) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        try:
            assert cli_update._download(f"{origin}/current.manifest", 7) == b"release"
            with not_adopted():
                cli_update._download(f"{origin}/oversized", 6)
            with not_adopted():
                cli_update._download(f"{origin}/redirect", 7)
            assert "/unexpected" not in requests
            assert cli_update._download(f"{origin}/current.manifest", 7) == b"release"
        finally:
            server.shutdown()
            worker.join(timeout=30)


PYTHON = (Path(__file__).resolve().parents[2] / ".python-version").read_text().strip()


def _signed_publication(
    tmp_path: Path,
    *,
    source_sha: str,
    channel: str = "stable",
    wheel: bytes | None = None,
    omit_images: bool = False,
    schema_version: int = 2,
    omit_cli_digest: bool = False,
    additive_descriptor: bool = False,
    wheel_name: str = "vonk_cluster_profiles-0.1.1-py3-none-any.whl",
) -> tuple[Path, dict[str, bytes]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    public_key = tmp_path / "installer-public.pem"
    public_key.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    wheel_buffer = io.BytesIO()
    with zipfile.ZipFile(wheel_buffer, "w") as archive:
        archive.writestr(
            "vonk_cluster_profiles-0.1.1.dist-info/METADATA",
            f"Metadata-Version: 2.4\nRequires-Python: >={PYTHON}\n",
        )
        archive.writestr(
            "cluster_profiles/build-identity.json",
            json.dumps(
                {
                    "schema_version": 2,
                    "control_contract_sha256": contract_fingerprint(_control_schema()),
                    "worker_contract_sha256": "d" * 64,
                    "source_sha": source_sha,
                    "release_version": "1.2.3",
                    "dependencies_exclude_newer": "2026-11-26T22:21:19Z",
                }
            ),
        )
        archive.writestr(
            "cluster_profiles/schemas/control-openapi.json",
            json.dumps(_control_schema()),
        )
        archive.writestr(
            "cluster_profiles/schemas/cli-update-contract.schema.json",
            json.dumps(_compatibility_schema()),
        )
    wheel = wheel if wheel is not None else wheel_buffer.getvalue()
    generation = "a" * 64
    prefix = f"artifacts/{channel}/releases/{generation}"
    wheel_path = f"{prefix}/cli/{wheel_name}"
    descriptor = {"path": f"{prefix}/example", "sha256": "a" * 64, "size": 1}
    # CLI proofs do not execute either native installer, but every signed
    # pointer field must bind actual immutable bytes rather than placeholders.
    bootstrap_objects = {
        "nas": b"#!/bin/sh\n# CLI fixture does not install a NAS.\nexit 64\n",
        "spark": b"#!/bin/sh\n# CLI fixture does not install a Spark.\nexit 64\n",
    }
    bootstraps = {
        kind: {
            "path": f"{prefix}/bootstraps/{kind}",
            "sha256": hashlib.sha256(content).hexdigest(),
            "size": len(content),
        }
        for kind, content in bootstrap_objects.items()
    }
    artifacts = {
        name: dict(descriptor)
        for name in (
            "agent-package-signature-linux-arm64",
            "spark-setup-linux-arm64",
            "spark-setup-signature-linux-arm64",
            "nas-payload",
            "nas-setup-wheel",
        )
    }
    artifacts["agent-package-linux-arm64"] = {
        **descriptor,
        "architecture": "linux-arm64",
        "host_signature": "a" * 128,
        "package_version": "1.2.3",
        "target_binary_digest": "a" * 64,
        "target_build_digest": "sha256:" + "a" * 64,
    }
    artifacts["cli-wheel"] = {
        "path": wheel_path,
        "sha256": hashlib.sha256(wheel).hexdigest(),
        "size": len(wheel),
    }
    release = {
        "schema_version": schema_version,
        "channel": channel,
        "generation": generation,
        "version": "1.2.3",
        "source_sha": source_sha,
        "images": {
            name: "ghcr.io/vonk/" + name + ":v1@sha256:" + "a" * 64
            for name in ("api", "worker", "litellm")
        },
        "artifacts": artifacts,
        "bootstraps": bootstraps,
    }
    if additive_descriptor:
        artifacts["cli-wheel"]["media_type"] = "application/zip"
    if omit_cli_digest:
        del artifacts["cli-wheel"]["sha256"]
    if omit_images:
        del release["images"]
    release_raw = (
        json.dumps(release, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    release_sig = (
        base64.b64encode(key.sign(release_raw, padding.PKCS1v15(), hashes.SHA256()))
        + b"\n"
    )
    claims = (
        f"schema_version={schema_version}\nchannel={channel}\n"
        f"generation={generation}\nversion=1.2.3\nsource_sha={source_sha}\n"
        f"expires_at={int(time.time()) + 3600}\n"
        f"release_path={prefix}/release.json\n"
        f"release_sha256={hashlib.sha256(release_raw).hexdigest()}\n"
        f"release_signature_path={prefix}/release.sig\n"
        f"release_signature_sha256={hashlib.sha256(release_sig).hexdigest()}\n"
        f"nas_path={bootstraps['nas']['path']}\n"
        f"nas_sha256={bootstraps['nas']['sha256']}\n"
        f"spark_path={bootstraps['spark']['path']}\n"
        f"spark_sha256={bootstraps['spark']['sha256']}\n"
    ).encode()
    pointer = (
        claims
        + b"signature="
        + base64.b64encode(key.sign(claims, padding.PKCS1v15(), hashes.SHA256()))
        + b"\n"
    )
    return public_key, {
        f"https://install.vonkforge.ai/artifacts/{channel}/current.manifest": pointer,
        f"https://install.vonkforge.ai/{prefix}/release.json": release_raw,
        f"https://install.vonkforge.ai/{prefix}/release.sig": release_sig,
        f"https://install.vonkforge.ai/{wheel_path}": wheel,
        **{
            f"https://install.vonkforge.ai/{prefix}/bootstraps/{kind}": content
            for kind, content in bootstrap_objects.items()
        },
    }


def test_version_is_offline_and_does_not_construct_controller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli.ControlClient,
        "from_environment",
        lambda: pytest.fail("Controller accessed"),
    )
    output = StringIO()
    with redirect_stdout(output):
        status = cli.main(("--json", "--version"))
    assert status == 0
    assert "version" in json.loads(output.getvalue())


def test_update_dispatches_before_controller_authentication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("VONK_CLI_UPDATE_CHANNEL", "dev")
    monkeypatch.setattr(
        cli.ControlClient,
        "from_environment",
        lambda: pytest.fail("Controller accessed"),
    )
    selected: list[str] = []

    def check(**kwargs):
        selected.append(kwargs["channel"])
        return {"updated": False, "update_available": False}

    monkeypatch.setattr(cli, "run_update", check)
    output = StringIO()
    with redirect_stdout(output):
        status = cli.main(("update", "--json"))
    assert status == 0
    assert selected == ["dev"]
    assert json.loads(output.getvalue()) == {
        "updated": False,
        "update_available": False,
    }


def test_update_installs_only_changed_signed_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_sha = "b" * 40
    key, objects = _signed_publication(tmp_path, source_sha=source_sha)
    seen: list[list[str]] = []
    monkeypatch.setattr(
        cli_update,
        "current_build",
        lambda: {"version": "0.1.1", "source_sha": "c" * 40},
    )

    def install(command, **kwargs):
        seen.append(command)
        # Installed as a uv tool, so the release's dependencies resolve and
        # the tool receipt follows the new wheel.
        assert command[1:6] == ["tool", "install", "--force", "--python", PYTHON]
        # Dependencies resolve as of the cutoff the release's build stamped.
        assert command[6:8] == ["--exclude-newer", "2026-11-26T22:21:19Z"]
        assert command[-1].endswith(".whl")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(cli_update, "_install", install)

    def download(url, maximum):
        return objects[url]

    checked = cli_update.run_update(
        channel="stable",
        public_key=key,
        origin="https://install.vonkforge.ai",
        apply=False,
        download=download,
    )
    assert checked["update_available"] is True
    assert not seen
    applied = cli_update.run_update(
        channel="stable",
        public_key=key,
        origin="https://install.vonkforge.ai",
        apply=True,
        download=download,
        compatibility_observation=_controller_observation,
    )
    assert applied["updated"] is True
    assert len(seen) == 1
    assert applied["previous"] == checked["current"]
    assert applied["current"] == {"version": "1.2.3", "source_sha": source_sha}
    assert applied["update_available"] is False

    monkeypatch.setattr(
        cli_update,
        "current_build",
        lambda: {"version": "1.2.3", "source_sha": source_sha},
    )
    wheel_bytes = next(value for url, value in objects.items() if url.endswith(".whl"))
    with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as archive:
        content_identity = cli_update.wheel_content_identity(archive)
    monkeypatch.setattr(
        cli_update, "installed_content_identity", lambda: content_identity
    )
    unchanged = cli_update.run_update(
        channel="stable",
        public_key=key,
        origin="https://install.vonkforge.ai",
        apply=True,
        download=download,
        compatibility_observation=_controller_observation,
    )
    assert unchanged["updated"] is False
    assert len(seen) == 1


def test_update_rejects_tampered_release_before_wheel_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, objects = _signed_publication(tmp_path, source_sha="b" * 40)
    pointer_url = "https://install.vonkforge.ai/artifacts/stable/current.manifest"
    objects[pointer_url] = objects[pointer_url].replace(
        b"channel=stable", b"channel=dev"
    )
    monkeypatch.setattr(
        cli_update,
        "_install",
        lambda *args, **kwargs: pytest.fail("wheel installed"),
    )
    with not_adopted():
        cli_update.run_update(
            channel="stable",
            public_key=key,
            origin="https://install.vonkforge.ai",
            apply=True,
            download=lambda url, maximum: objects[url],
        )


def test_update_rejects_signed_release_missing_cli_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key, objects = _signed_publication(
        tmp_path, source_sha="b" * 40, omit_cli_digest=True
    )
    installed = []
    monkeypatch.setattr(
        cli_update, "_install", lambda *args, **kwargs: installed.append(args)
    )
    with not_adopted():
        cli_update.run_update(
            channel="stable",
            public_key=key,
            origin="https://install.vonkforge.ai",
            apply=True,
            download=lambda url, maximum: objects[url],
        )
    assert installed == []


def test_interactive_notice_never_fetches_on_ordinary_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _ = _signed_publication(tmp_path, source_sha="b" * 40)
    monkeypatch.setattr(cli_update, "INSTALLER_PUBLIC_KEY", key)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(
        cli_update,
        "run_update",
        lambda **kwargs: pytest.fail("network check blocked ordinary command"),
    )
    assert cli_update.interactive_notice() is None
    cache = tmp_path / "vonkctl" / "update-notice.json"
    cache.parent.mkdir()
    cache.write_text(
        json.dumps(
            {
                "checked_at": int(time.time()),
                "verified": True,
                "channel": "stable",
                "origin": "https://install.vonkforge.ai",
                "update_available": True,
                "source_sha": cli_update.current_build()["source_sha"],
                "version": cli_update.current_build()["version"],
                "key_sha256": hashlib.sha256(key.read_bytes()).hexdigest(),
            }
        )
    )
    assert cli_update.interactive_notice() is not None
    (tmp_path / "other").mkdir()
    other_key, _ = _signed_publication(tmp_path / "other", source_sha="d" * 40)
    monkeypatch.setattr(cli_update, "INSTALLER_PUBLIC_KEY", other_key)
    assert cli_update.interactive_notice() is None


def test_interactive_command_schedules_without_blocking_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli, "begin_interactive_update_check", cli_update.begin_interactive_update_check
    )
    key, _ = _signed_publication(tmp_path, source_sha="b" * 40)
    monkeypatch.setattr(cli_update, "INSTALLER_PUBLIC_KEY", key)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    seen: list[list[str]] = []
    held: list[int] = []
    monkeypatch.setattr(
        cli_update, "run_update", lambda **kwargs: pytest.fail("network blocked CLI")
    )
    monkeypatch.setattr(
        cli_update.subprocess,
        "Popen",
        lambda command, **kwargs: (
            seen.append(command),
            held.append(os.dup(kwargs["pass_fds"][0])),
        ),
    )
    monkeypatch.setattr(cli, "run_controller", lambda *args: {"state": "ready"})
    monkeypatch.setattr(cli, "_emit", lambda *args: None)

    class InteractiveError(StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(cli.sys, "stderr", InteractiveError())
    monkeypatch.setattr(cli.sys, "stdin", InteractiveError())
    assert cli.main(("profile", "list"), control_client=object()) == 0
    assert len(seen) == 1
    assert seen[0][1:4] == ["-m", "cluster_profiles.cli_update", "--background-notice"]
    assert cli.main(("profile", "list"), control_client=object()) == 0
    assert len(seen) == 1
    lock = tmp_path / "vonkctl" / "update-notice.lock"
    stale = time.time() - 31
    os.utime(lock, (stale, stale))
    assert cli.main(("profile", "list"), control_client=object()) == 0
    assert len(seen) == 1
    for descriptor in held:
        os.close(descriptor)
    assert cli.main(("profile", "list"), control_client=object()) == 0
    assert len(seen) == 2
    for descriptor in held[1:]:
        os.close(descriptor)

    def failed_spawn(command, **kwargs):
        raise OSError("background process unavailable")

    monkeypatch.setattr(cli_update.subprocess, "Popen", failed_spawn)
    assert cli.main(("profile", "list"), control_client=object()) == 0
    assert lock.exists()


def test_background_notice_accepts_only_signed_current_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, objects = _signed_publication(tmp_path, source_sha="b" * 40)
    monkeypatch.setattr(cli_update, "INSTALLER_PUBLIC_KEY", key)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(
        cli_update,
        "current_build",
        lambda: {"version": "0.1.1", "source_sha": "c" * 40},
    )
    observed: list[str] = []

    def download(url: str, maximum: int) -> bytes:
        observed.append(url)
        return objects[url]

    cli_update.background_notice_check(download=download)
    assert cli_update.interactive_notice() is not None
    assert any(url.endswith(".whl") for url in observed)

    pointer = "https://install.vonkforge.ai/artifacts/stable/current.manifest"
    objects[pointer] = objects[pointer].replace(b"channel=stable", b"channel=dev")
    cli_update.background_notice_check(download=download)
    assert cli_update.interactive_notice() is None
    seen: list[list[str]] = []
    monkeypatch.setattr(
        cli_update.subprocess,
        "Popen",
        lambda command, **kwargs: seen.append(command),
    )
    cli_update.begin_interactive_update_check()
    assert not seen
    cache = tmp_path / "vonkctl" / "update-notice.json"
    failed = json.loads(cache.read_text())
    failed["checked_at"] -= 901
    cache.write_text(json.dumps(failed))
    cli_update.begin_interactive_update_check()
    assert len(seen) == 1


def test_background_module_checks_configured_channel_and_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, objects = _signed_publication(tmp_path, source_sha="b" * 40, channel="dev")
    monkeypatch.setenv("VONK_CLI_UPDATE_CHANNEL", "dev")
    monkeypatch.setattr(cli_update, "INSTALLER_PUBLIC_KEY", key)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    assert cli_update.interactive_notice() is None
    lock = tmp_path / "cache" / "vonkctl" / "update-notice.lock"
    lock.parent.mkdir(parents=True)
    lock.touch()
    monkeypatch.setattr(
        cli_update, "_download", lambda url, maximum, timeout: objects[url]
    )
    monkeypatch.setattr(
        cli_update.sys, "argv", ["cli_update.py", "--background-notice"]
    )
    assert cli_update._background_main() == 0
    assert lock.exists()
    assert cli_update.interactive_notice() == "Accepted vonkctl update available."
    monkeypatch.setenv("VONK_CLI_UPDATE_CHANNEL", "stable")
    assert cli_update.interactive_notice() is None


def test_offline_version_and_json_command_do_not_schedule_notices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _ = _signed_publication(tmp_path, source_sha="b" * 40)
    monkeypatch.setattr(cli_update, "INSTALLER_PUBLIC_KEY", key)
    monkeypatch.setattr(
        cli, "begin_interactive_update_check", lambda: pytest.fail("scheduled check")
    )
    monkeypatch.setattr(cli, "run_controller", lambda *args: {"state": "ready"})
    monkeypatch.setattr(cli, "_emit", lambda *args: None)

    class InteractiveError(StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(cli.sys, "stderr", InteractiveError())
    assert cli.main(("--version",)) == 0
    assert cli.main(("--json", "profile", "list"), control_client=object()) == 0


def _install_cli_wheel(uv: str, venv: Path, wheel: Path) -> Path:
    """Install a built CLI wheel with --no-deps and link its locked dependencies.

    scripts/dev/sync-cli-dependencies prepares the CLI's own dependency
    environment; the test never resolves or downloads a dependency.
    """

    root = Path(__file__).resolve().parents[2]

    found, reason = cli_dependencies.site_packages(root)
    if found is None:
        message = f"the CLI dependency environment is unusable: {reason}"
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail(message, pytrace=False)
        pytest.skip(message)
    dependencies = [found]
    subprocess.run(
        [uv, "venv", "--python", sys.executable, str(venv)],
        check=True,
        capture_output=True,
        text=True,
    )
    python = venv / "bin" / "python"
    installed = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--python",
            str(python),
            str(wheel),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert installed.returncode == 0, installed.stderr
    [site_packages] = venv.glob("lib/python3.*/site-packages")
    (site_packages / "vonk-cli-dependencies.pth").write_text(
        f"{dependencies[0]}\n", encoding="utf-8"
    )
    return python


@pytest.mark.parametrize(
    "api",
    [
        {"source_sha": None, "control_contract_sha256": None},
        {"source_sha": "a" * 40, "control_contract_sha256": "0" * 64},
    ],
)
def test_signed_client_update_trusts_accepted_bytes_despite_projection_drift(
    tmp_path, monkeypatch, api
) -> None:
    key, objects = _signed_publication(tmp_path, source_sha="b" * 40)
    current = {"version": "0.1.1", "source_sha": "c" * 40}
    monkeypatch.setattr(cli_update, "current_build", lambda: current)
    monkeypatch.setattr(
        cli_update,
        "_install",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0),
    )
    result = cli_update.run_update(
        channel="stable",
        public_key=key,
        origin="https://install.vonkforge.ai",
        apply=True,
        download=lambda url, _maximum: objects[url],
        compatibility_observation=lambda: {**_controller_observation(), "api": api},
    )
    assert result["updated"] is True
    current_result = result["current"]
    controller_result = result["controller"]
    assert isinstance(current_result, dict)
    assert current_result["source_sha"] == "b" * 40
    assert isinstance(controller_result, dict)
    assert controller_result["api"] == api


@pytest.mark.parametrize(
    "change",
    [
        {
            "worker_compatibility": "unknown",
            "worker_issue": "worker-source-mixed",
            "worker_source_sha": None,
        },
        {"worker_count": 0},
        {"worker_source_sha": None},
        {"expected_worker_contract_sha256": None},
        {"worker_contract_sha256": "0" * 64},
        {"compatibility_schema_sha256": "0" * 64},
    ],
)
def test_update_keeps_worker_observations_informational(tmp_path, monkeypatch, change):
    key, objects = _signed_publication(tmp_path, source_sha="b" * 40)
    current = {"version": "0.1.1", "source_sha": "c" * 40}
    monkeypatch.setattr(cli_update, "current_build", lambda: current)
    monkeypatch.setattr(
        cli_update,
        "_install",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0),
    )
    result = cli_update.run_update(
        channel="stable",
        public_key=key,
        origin="https://install.vonkforge.ai",
        apply=True,
        download=lambda url, _maximum: objects[url],
        compatibility_observation=lambda: {**_controller_observation(), **change},
    )
    assert result["updated"] is True
    assert result["controller"] == {**_controller_observation(), **change}


def _require_signed_update_lane() -> None:
    if os.environ.get("VONK_SIGNED_UPDATE_LANE_ENABLED") != "1":
        pytest.skip("run the designated hosted signed CLI update proof lane")


def _prepare_signed_update_tool(
    tmp_path_factory: pytest.TempPathFactory, *, prior_root: Path | None = None
):
    """Build and install once; no test resolves dependencies over the network."""
    _require_signed_update_lane()
    cache = Path(os.environ["VONK_SIGNED_UPDATE_CACHE"])
    assert cache.is_dir(), "locked resolver cache is absent"
    assert any(cache.iterdir()), "locked resolver cache is absent"
    interpreters = Path(os.environ["UV_PYTHON_INSTALL_DIR"])
    assert interpreters.is_dir(), "the hosted managed interpreter directory is absent"
    uv = shutil.which("uv")
    if uv is None or sys.version_info[:2] != tuple(map(int, PYTHON.split("."))):
        message = f"installed update proof requires uv and Python {PYTHON}"
        if os.environ.get("CI", "").lower() == "true":
            pytest.fail(message, pytrace=False)
        pytest.skip(message)
    workspace = tmp_path_factory.mktemp("signed-cli-tool")
    temporary = workspace / "temporary"
    temporary.mkdir()
    root = Path(__file__).resolve().parents[2]
    environment = {
        "PATH": os.pathsep.join(
            (str(Path(uv).parent), str(Path(sys.executable).parent), os.defpath)
        ),
        "HOME": str(Path.home()),
        "TMPDIR": str(temporary),
        "XDG_CACHE_HOME": str(workspace / "xdg-cache"),
        "XDG_CONFIG_HOME": str(workspace / "xdg-config"),
        "XDG_DATA_HOME": str(workspace / "xdg-data"),
        "PYTHONPATH": "",
        "PYTHONNOUSERSITE": "1",
        "UV_TOOL_DIR": str(workspace / "tools"),
        "UV_TOOL_BIN_DIR": str(workspace / "bin"),
        "UV_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_PYTHON_INSTALL_DIR": str(interpreters),
        "VONK_CLI_UPDATE_NOTICES": "0",
        "NO_PROXY": "127.0.0.1,localhost",
        "UV_CACHE_DIR": str(cache),
    }
    old_root = prior_root or root
    if prior_root is None:
        # Provenance stamps alone do not change package content. Give the old
        # fixture a real package difference so this lane exercises replacement.
        old_root = workspace / "old-source"
        for directory in (
            "src",
            "schemas",
            "scripts",
            "tools",
            "control",
            "agent_protocol",
            "nas_setup",
            "qualification",
            "inventory",
        ):
            shutil.copytree(
                root / directory,
                old_root / directory,
                ignore=shutil.ignore_patterns(
                    ".venv", "node_modules", "__pycache__", "dist", ".pytest_cache"
                ),
            )
        for relative in (
            "pyproject.toml",
            "uv.lock",
            "install/installer-release-public.pem",
            "rust/crates/vonk-agent-protocol/schema/wire.json",
        ):
            target = old_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / relative, target)
        (old_root / "src/cluster_profiles/update_fixture_marker.py").write_text(
            '"""Package member present only in the old update fixture."""\n'
        )
    wheels = []
    for name, build_root, source, version in (
        (
            "old",
            old_root,
            _source_revision(prior_root) if prior_root else "c" * 40,
            "0.1.1",
        ),
        ("accepted", root, _source_revision(root) if prior_root else "b" * 40, "1.2.3"),
    ):
        directory = workspace / name
        built = subprocess.run(
            [
                sys.executable,
                "-m",
                "hatchling",
                "build",
                "--target",
                "wheel",
                "--directory",
                str(directory),
            ],
            cwd=build_root,
            env={
                **environment,
                "UV_PROJECT_ENVIRONMENT": str(Path(sys.executable).parent.parent),
                "VONK_BUILD_SOURCE_SHA": source,
                "VONK_BUILD_RELEASE_VERSION": version,
            },
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert built.returncode == 0, built.stderr
        [wheel] = directory.glob("vonk_cluster_profiles-*-py3-none-any.whl")
        wheels.append(wheel)
    installed = subprocess.run(
        [uv, "tool", "install", "--force", "--python", PYTHON, str(wheels[0])],
        env=environment,
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert installed.returncode == 0, installed.stderr
    executable = workspace / "bin" / "vonkctl"
    python = workspace / "tools" / "vonk-cluster-profiles" / "bin" / "python"
    assert executable.is_file()
    assert python.is_file()
    return workspace, environment, executable, python, wheels[1]


def _source_revision(root: Path) -> str:
    # Workflow checkout validation owns provenance; the test consumes explicit
    # source identities and also checks the resulting wheel's signed identity.
    name = (
        "VONK_PRIOR_STABLE_SOURCE_SHA"
        if root == Path(os.environ["VONK_PRIOR_STABLE_CLI_ROOT"]).resolve()
        else "VONK_TRANSITION_SOURCE_SHA"
    )
    revision = os.environ[name]
    assert len(revision) == 40
    assert all(c in "0123456789abcdef" for c in revision)
    return revision


@pytest.fixture(scope="module")
def signed_update_tool(tmp_path_factory: pytest.TempPathFactory):
    return _prepare_signed_update_tool(tmp_path_factory)


@pytest.fixture(scope="module")
def transition_signed_update_tool(tmp_path_factory: pytest.TempPathFactory):
    _require_signed_update_lane()
    prior = Path(os.environ["VONK_PRIOR_STABLE_CLI_ROOT"]).resolve()
    return _prepare_signed_update_tool(tmp_path_factory, prior_root=prior)


def _proof_tls_files(workspace: Path) -> tuple[Path, Path]:

    tls_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(tls_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(tls_key, hashes.SHA256())
    )
    cert_path, tls_key_path = workspace / "tls.pem", workspace / "tls-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    tls_key_path.write_bytes(
        tls_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, tls_key_path


@pytest.mark.linux_only
@pytest.mark.slow(60)  # Two real updater processes, one actual offline uv replacement.
def test_installed_cli_signed_update_replaces_actual_uv_tool(
    signed_update_tool,
) -> None:
    """Catch verified bytes followed by a fake success or wrong-environment install."""
    workspace, environment, executable, python, wheel = signed_update_tool
    key, objects = _signed_publication(
        workspace, source_sha="b" * 40, wheel=wheel.read_bytes(), wheel_name=wheel.name
    )
    cert_path, tls_key_path = _proof_tls_files(workspace)
    responses = {
        url.removeprefix("https://install.vonkforge.ai"): content
        for url, content in objects.items()
    }
    compatibility = _controller_observation()
    with zipfile.ZipFile(wheel) as archive:
        candidate_identity = json.loads(
            archive.read("cluster_profiles/build-identity.json")
        )
    compatibility["expected_worker_contract_sha256"] = candidate_identity[
        "worker_contract_sha256"
    ]
    compatibility["worker_contract_sha256"] = candidate_identity[
        "worker_contract_sha256"
    ]
    responses["/api/cli/contract"] = json.dumps(compatibility).encode()
    # The Controller has moved its whole-platform transport to NDJSON. The
    # previously installed stable updater must use only its bounded authority.
    responses["/api/platform"] = b'{"kind":"observation-header"}\n'
    token = os.urandom(32).hex()
    token_path = workspace / "test-controller-token"
    token_path.write_text(token)
    token_path.chmod(0o600)
    environment = {**environment, "VONK_CONTROL_TOKEN_FILE": str(token_path)}
    wheel_path = next(path for path in responses if path.endswith(".whl"))
    requests = []

    class PublicationHost(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            if (
                self.path == "/api/cli/contract"
                and self.headers.get("Authorization") != f"Bearer {token}"
            ):
                self.send_response(401)
                self.end_headers()
                return
            content = responses.get(self.path)
            self.send_response(200 if content is not None else 404)
            self.send_header(
                "Content-Type",
                "application/x-ndjson"
                if self.path == "/api/platform"
                else "application/json",
            )
            self.end_headers()
            self.wfile.write(content or b"")

        def log_message(self, format: str, *args: object) -> None:
            pass

    def invoke(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            env={**environment, "SSL_CERT_FILE": str(cert_path)},
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    def identity() -> dict[str, Any]:
        observed = invoke([str(executable), "--json", "--version"])
        assert observed.returncode == 0, observed.stderr
        return json.loads(observed.stdout)

    before = identity()
    assert before == {
        "version": "0.1.1",
        "source_sha": "c" * 40,
        "control_contract_sha256": candidate_identity["control_contract_sha256"],
    }
    receipt_path = python.parent.parent / "uv-receipt.toml"
    before_tool_receipt = receipt_path.read_bytes()
    marker = (
        python.parent.parent
        / f"lib/python{PYTHON}/site-packages/cluster_profiles/update_fixture_marker.py"
    )
    assert marker.is_file()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, tls_key_path)
    with ThreadingHTTPServer(("127.0.0.1", 0), PublicationHost) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        origin = f"https://127.0.0.1:{server.server_port}"
        environment = {**environment, "VONK_CONTROL_URL": origin}
        # Import from the installed tool, with no repository import path. Both
        # HTTPS verification and run_update's uv subprocess are unmodified.
        driver = (
            "import json,sys; from pathlib import Path; "
            "from cluster_profiles import cli_update; "
            "assert Path(cli_update.__file__).is_relative_to(sys.prefix); "
            "print(json.dumps(cli_update.run_update(channel='stable',apply=True,"
            "origin=sys.argv[1],public_key=Path(sys.argv[2]))))"
        )
        try:
            responses[wheel_path] = b"!" + responses[wheel_path][1:]
            rejected = invoke([str(python), "-c", driver, origin, str(key)])
            assert rejected.returncode != 0
            assert identity() == before
            assert receipt_path.read_bytes() == before_tool_receipt
            responses[wheel_path] = wheel.read_bytes()
            applied = invoke([str(python), "-c", driver, origin, str(key)])
            assert applied.returncode == 0, applied.stderr
            receipt = json.loads(applied.stdout)
            after = identity()
            assert after == {
                "version": "1.2.3",
                "source_sha": "b" * 40,
                "control_contract_sha256": candidate_identity[
                    "control_contract_sha256"
                ],
            }
            assert not marker.exists()
            assert receipt["updated"] is True
            assert receipt["compatibility"] == "compatible"
            assert receipt["previous"] == {
                key: before[key] for key in ("version", "source_sha")
            }
            assert receipt["current"] == {
                key: after[key] for key in ("version", "source_sha")
            }
            assert requests.count(wheel_path) == 2
            assert requests.count("/api/cli/contract") == 1
            # The real installed METADATA equals the wheel's: no reinstall loop.
            again = invoke([str(python), "-c", driver, origin, str(key)])
            assert again.returncode == 0, again.stderr
            assert json.loads(again.stdout)["updated"] is False
            assert "/api/platform" not in requests
            # uv's real tool receipt must now reference the installed accepted
            # bytes rather than retaining the initial fixture wheel.
            tool_receipt = (python.parent.parent / "uv-receipt.toml").read_text()
            assert str(workspace / "old") not in tool_receipt
            assert "vonkctl-update-" in tool_receipt
        finally:
            server.shutdown()
            worker.join(timeout=30)


@pytest.mark.linux_only
@pytest.mark.slow(60)  # Real old/new builds, TLS Controller and offline uv install.
def test_installed_stable_cli_updates_after_actual_controller_ndjson_transition(
    transition_signed_update_tool, monkeypatch
) -> None:
    """Prove the trusted bootstrap when an old release schema refuses an epoch."""

    workspace, environment, executable, python, candidate_wheel = (
        transition_signed_update_tool
    )
    root = Path(__file__).resolve().parents[2]
    prior = Path(os.environ["VONK_PRIOR_STABLE_CLI_ROOT"]).resolve()
    current_source = _source_revision(root)
    prior_source = _source_revision(prior)
    # The real server executes the exact reviewed root whose identity the build
    # stamps. A candidate's expected identity alone cannot bless foreign code.
    for module in (api_module, platform_observation, worker_module):
        module_file = module.__file__
        assert isinstance(module_file, str)
        assert Path(module_file).resolve().is_relative_to(root / "control/src")
    assert Path(runtime_identity.__file__).resolve().is_relative_to(root / "src")
    [old_wheel] = (workspace / "old").glob("*.whl")
    with zipfile.ZipFile(old_wheel) as archive:
        old_identity = verified_wheel_identity(
            archive, source_sha=prior_source, version="0.1.1"
        )
        old_stable_resource = archive.read(
            "cluster_profiles/schemas/cli-update-contract.schema.json"
        )
    with zipfile.ZipFile(candidate_wheel) as archive:
        candidate_identity = verified_wheel_identity(
            archive, source_sha=current_source, version="1.2.3"
        )
        candidate_stable_resource = archive.read(
            "cluster_profiles/schemas/cli-update-contract.schema.json"
        )
    assert (
        old_identity.control_contract_sha256
        != candidate_identity.control_contract_sha256
    )
    assert (
        hashlib.sha256(old_stable_resource).digest()
        == hashlib.sha256(candidate_stable_resource).digest()
    )
    assert prior_source != current_source
    # These are actual wheel producer facts, additionally bound above to the
    # executing source root and below to the server's own compiled API graph.
    monkeypatch.setattr(
        platform_observation, "packaged_runtime_identity", lambda: candidate_identity
    )
    monkeypatch.setattr(
        build_identity, "packaged_runtime_identity", lambda: candidate_identity
    )
    engine = create_engine(f"sqlite:///{workspace / 'controller.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)

    def clock():
        return datetime.now(UTC)

    recorder = WorkerHeartbeatRecorder(
        sessions,
        process_instance_id=hashlib.sha256(b"actual-transition-worker").hexdigest(),
        clock=clock,
    )
    recorder.completed_loop()

    class ReadOnlyJobs:
        def enqueue(self, *_args, **_kwargs):
            raise AssertionError("update compatibility cannot enqueue Controller work")

        def get(self, job_id):
            raise KeyError(job_id)

    codec = TokenCodec(os.urandom(32))
    app = create_app(
        jobs=ReadOnlyJobs(),
        tokens=codec,
        platform_observer=PlatformObserver(sessions, clock=clock),
        # As production builds it: the CLI-token routes vonkctl calls exist
        # only with the browser authority.
        browser_auth=BrowserAuthService(sessions, clock=clock),
    )
    # The candidate wheel stamps the contract it ships: the served one, read
    # through the generator's one opener.
    generator = runpy.run_path(
        str(
            Path(__file__).resolve().parents[2] / "scripts/dev/generate-control-clients"
        )
    )
    assert (
        contract_fingerprint(generator["cli_schema"](app))
        == candidate_identity.control_contract_sha256
    )
    token = codec.issue(
        Actor("viewer", "viewer"), ttl_seconds=180, now=int(time.time())
    )
    token_path = workspace / "transition-controller-token"
    token_path.write_text(token)
    token_path.chmod(0o600)
    cert_path, tls_key_path = _proof_tls_files(workspace)
    key, objects = _signed_publication(
        workspace,
        source_sha=current_source,
        wheel=candidate_wheel.read_bytes(),
        wheel_name=candidate_wheel.name,
    )
    responses = {
        url.removeprefix("https://install.vonkforge.ai"): content
        for url, content in objects.items()
    }
    [wheel_path] = [path for path in responses if path.endswith(".whl")]
    api_responses = []

    async def traced_app(scope, receive, send):
        async def traced_send(message):
            if message["type"] == "http.response.start":
                api_responses.append(
                    (
                        scope["path"],
                        message["status"],
                        dict(message["headers"]).get(b"content-type", b"").decode(),
                    )
                )
            await send(message)

        await app(scope, receive, traced_send)

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    control_origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
    controller = uvicorn.Server(
        uvicorn.Config(
            traced_app,
            ssl_keyfile=str(tls_key_path),
            ssl_certfile=str(cert_path),
            lifespan="off",
            log_level="warning",
            access_log=False,
        )
    )
    controller_thread = Thread(
        target=lambda: controller.run(sockets=[listener]), daemon=True
    )
    worker_stop = Event()
    worker_errors = []

    def renew_worker():
        while not worker_stop.wait(1):
            try:
                recorder.completed_loop()
            except (SQLAlchemyError, OSError, ValueError) as error:
                worker_errors.append(error)
                return

    worker_thread = Thread(target=renew_worker, daemon=True)

    class PublicationHost(BaseHTTPRequestHandler):
        def do_GET(self):
            content = responses.get(self.path)
            self.send_response(200 if content is not None else 404)
            self.end_headers()
            self.wfile.write(content or b"")

        def log_message(self, format: str, *args: object) -> None:
            pass

    environment = {
        **environment,
        "SSL_CERT_FILE": str(cert_path),
        "CURL_CA_BUNDLE": str(cert_path),
        "VONK_CONTROL_URL": control_origin,
        "VONK_CONTROL_TOKEN_FILE": str(token_path),
    }

    def invoke(command):
        return subprocess.run(
            command,
            env=environment,
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    def identity():
        response = invoke([str(executable), "--json", "--version"])
        assert response.returncode == 0, response.stderr
        return json.loads(response.stdout)

    try:
        controller_thread.start()
        worker_thread.start()
        deadline = time.monotonic() + 30
        while not controller.started and time.monotonic() < deadline:
            assert controller_thread.is_alive(), "genuine Controller did not start"
            time.sleep(0.02)
        assert controller.started
        tls_context = ssl.create_default_context(cafile=str(cert_path))
        client = ControlClient(
            control_origin,
            token_path,
            opener=lambda request, timeout: cli_update.urllib.request.urlopen(
                request, timeout=timeout, context=tls_context
            ),
        )
        platform = PlatformObservation.model_validate_json(
            json.dumps(client.get("/api/platform"))
        )
        assert platform.api.source_sha == current_source
        assert platform.workers is not None
        assert len(platform.workers) == 1
        assert platform.workers[0].source_sha == current_source
        assert api_responses[-1] == ("/api/platform", 200, OBSERVATION_MEDIA_TYPE)
        assert client.get("/api/cli/contract")["worker_compatibility"] == "compatible"
        before = identity()
        assert before == {
            "version": "0.1.1",
            "source_sha": prior_source,
            "control_contract_sha256": old_identity.control_contract_sha256,
        }
        tool_receipt_path = python.parent.parent / "uv-receipt.toml"
        before_tool_receipt = tool_receipt_path.read_bytes()
        boundary = len(api_responses)
        with ThreadingHTTPServer(("127.0.0.1", 0), PublicationHost) as publication:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert_path, tls_key_path)
            publication.socket = context.wrap_socket(
                publication.socket, server_side=True
            )
            publication_thread = Thread(target=publication.serve_forever, daemon=True)
            publication_thread.start()
            origin = f"https://127.0.0.1:{publication.server_port}"
            driver = "import json,sys; from pathlib import Path; from cluster_profiles import cli_update; assert Path(cli_update.__file__).is_relative_to(sys.prefix); print(json.dumps(cli_update.run_update(channel='stable',apply=False,origin=sys.argv[1],public_key=Path(sys.argv[2]))))"
            try:
                # The frozen CLI cannot consume the current NAS wheel release
                # contract. Its refusal must preserve the installed tool before
                # the independently trusted bootstrap replaces it.
                preview = invoke([str(python), "-c", driver, origin, str(key)])
                assert preview.returncode == 1, preview.stderr
                assert preview.stdout == ""
                assert "CliUpdateError: immutable release is invalid" in preview.stderr
                assert identity() == before
                assert tool_receipt_path.read_bytes() == before_tool_receipt
                assert api_responses[boundary:] == []

                # Render the official publisher endpoint from this exact
                # reviewed source, independently of the candidate wheel.
                bootstrap = workspace / "signed-vonkctl-bootstrap"
                render = invoke(
                    [
                        sys.executable,
                        "-c",
                        (
                            "import runpy,sys; from pathlib import Path; "
                            "root=Path(sys.argv[1]); "
                            "sys.path.insert(0,str(root/'scripts/release')); "
                            "publisher=runpy.run_path(str(root/'scripts/release/publication/common.py')); "
                            "rendered=publisher['_render_channel_endpoint']"
                            "('cli','stable',sys.argv[2],Path(sys.argv[3]).read_bytes()); "
                            "Path(sys.argv[4]).write_bytes(rendered)"
                        ),
                        str(root),
                        origin,
                        str(key),
                        str(bootstrap),
                    ]
                )
                assert render.returncode == 0, render.stderr
                bootstrap_bytes = bootstrap.read_bytes()
                responses["/vonkctl"] = bootstrap_bytes
                downloaded = invoke(
                    [
                        "curl",
                        "-fsSL",
                        "--proto",
                        "=https",
                        "--tlsv1.2",
                        f"{origin}/vonkctl",
                        "-o",
                        str(bootstrap),
                    ]
                )
                assert downloaded.returncode == 0, downloaded.stderr
                assert bootstrap.read_bytes() == bootstrap_bytes
                bootstrap_environment = {
                    **environment,
                    "VONK_INSTALL_BASE_URL": origin,
                }

                def install_bootstrap():
                    return subprocess.run(
                        ["sh", str(bootstrap)],
                        env=bootstrap_environment,
                        cwd=workspace,
                        capture_output=True,
                        text=True,
                        timeout=180,
                        check=False,
                    )

                responses[wheel_path] = b"!" + responses[wheel_path][1:]
                rejected = install_bootstrap()
                assert rejected.returncode != 0, rejected.stdout
                assert identity() == before
                assert tool_receipt_path.read_bytes() == before_tool_receipt
                responses[wheel_path] = candidate_wheel.read_bytes()
                applied = install_bootstrap()
                assert applied.returncode == 0, applied.stderr
                assert "vonkctl 1.2.3 is installed" in applied.stdout
                after = identity()
                assert not worker_errors
                assert worker_thread.is_alive()
                assert after == {
                    "version": "1.2.3",
                    "source_sha": current_source,
                    "control_contract_sha256": candidate_identity.control_contract_sha256,
                }
                assert tool_receipt_path.read_bytes() != before_tool_receipt
                assert api_responses[boundary:] == []
                installed_platform = invoke([str(executable), "platform", "--json"])
                assert installed_platform.returncode == 0, installed_platform.stderr
                installed_observation = PlatformObservation.model_validate_json(
                    installed_platform.stdout
                )
                assert installed_observation.api.source_sha == current_source
                assert installed_observation.workers is not None
                assert len(installed_observation.workers) == 1
                assert installed_observation.workers[0].source_sha == current_source
                assert api_responses[boundary:] == [
                    ("/api/platform", 200, OBSERVATION_MEDIA_TYPE)
                ]
            finally:
                publication.shutdown()
                publication_thread.join(timeout=30)
                assert not publication_thread.is_alive(), (
                    "publication fixture did not stop"
                )
    finally:
        try:
            worker_stop.set()
            if worker_thread.ident is not None:
                worker_thread.join(timeout=30)
            controller.should_exit = True
            if controller_thread.ident is not None:
                controller_thread.join(timeout=30)
            assert not worker_thread.is_alive(), "worker fixture did not stop"
            assert not controller_thread.is_alive(), "Controller fixture did not stop"
        finally:
            listener.close()
            engine.dispose()


@pytest.mark.parametrize("schema_version", [2, 3])
def test_update_installs_across_release_format_changes(
    tmp_path, monkeypatch, schema_version
):

    key, objects = _signed_publication(
        tmp_path,
        source_sha="b" * 40,
        schema_version=schema_version,
        additive_descriptor=True,
    )
    # Freeze the older installer schema without depending on repository history.
    old_schema = json.loads(
        Path("schemas/install-release-manifest.schema.json").read_text()
    )
    images = old_schema["$defs"]["InstallerReleaseImages"]
    del images["properties"]["litellm"]
    images["required"].remove("litellm")
    release_raw = next(v for k, v in objects.items() if k.endswith("release.json"))
    with not_adopted():
        Draft202012Validator(old_schema).validate(json.loads(release_raw))
    old_schema_path = tmp_path / "install-release-manifest.schema.json"
    old_schema_path.write_text(json.dumps(old_schema))
    packaged = cli_update.files("cluster_profiles")

    class OlderPackage:
        def joinpath(self, path):
            if path == "schemas/install-release-manifest.schema.json":
                return old_schema_path
            return packaged.joinpath(path)

    monkeypatch.setattr(cli_update, "files", lambda package: OlderPackage())
    monkeypatch.setattr(
        cli_update,
        "current_build",
        lambda: {"version": "0.1.1", "source_sha": "c" * 40},
    )
    monkeypatch.setattr(cli_update.shutil, "which", lambda command: "/verified/uv")
    installed = []

    def install(command, **kwargs):
        installed.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(cli_update, "_install", install)
    result = cli_update.run_update(
        channel="stable",
        origin="https://install.vonkforge.ai",
        apply=True,
        public_key=key,
        download=lambda url, maximum: objects[url],
        compatibility_observation=_controller_observation,
    )
    assert result["updated"] is True
    assert len(installed) == 1
    request_update = cli_update.run_update
    fresh = request_update(
        channel="stable",
        origin="https://install.vonkforge.ai",
        apply=False,
        public_key=key,
        download=lambda url, maximum: objects[url],
    )
    assert fresh["update_available"] is True


@pytest.mark.parametrize("target", ["release.json", "cli-wheel"])
def test_update_refuses_tampered_bytes_then_allows_fresh_update(
    tmp_path, monkeypatch, target
):
    key, objects = _signed_publication(tmp_path, source_sha="b" * 40, schema_version=3)
    url = (
        next(
            k for k in objects if k.endswith("release.json") if target == "release.json"
        )
        if target == "release.json"
        else next(k for k in objects if k.endswith(".whl"))
    )
    original = objects[url]
    objects[url] = original + b"tampered"
    installed = []
    monkeypatch.setattr(
        cli_update,
        "current_build",
        lambda: {"version": "0.1.1", "source_sha": "c" * 40},
    )
    monkeypatch.setattr(cli_update.shutil, "which", lambda command: "/verified/uv")

    def install(command, **kwargs):
        installed.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(cli_update, "_install", install)

    def update():
        return cli_update.run_update(
            channel="stable",
            origin="https://install.vonkforge.ai",
            apply=True,
            public_key=key,
            download=lambda url, maximum: objects[url],
            compatibility_observation=_controller_observation,
        )

    with not_adopted():
        update()
    assert not installed
    objects[url] = original
    assert update()["updated"] is True
    assert len(installed) == 1


def _unauthorized() -> dict[str, object]:
    raise ControlUnauthorized(401, "denied")


def _unreachable() -> dict[str, object]:
    raise ConnectionRefusedError


def _not_configured() -> dict[str, object]:
    raise ControlNotConfigured


@pytest.mark.parametrize(
    "observation", [_unauthorized, _unreachable, _not_configured, dict]
)
def test_update_installs_without_a_controller_observation(
    tmp_path, monkeypatch, observation
):
    key, objects = _signed_publication(tmp_path, source_sha="b" * 40)
    monkeypatch.setattr(
        cli_update,
        "current_build",
        lambda: {"version": "0.1.1", "source_sha": "c" * 40},
    )
    installed = []
    monkeypatch.setattr(cli_update.shutil, "which", lambda _: "uv")
    monkeypatch.setattr(
        cli_update,
        "_install",
        lambda command, **kwargs: (
            installed.append(command),
            subprocess.CompletedProcess(command, 0),
        )[1],
    )
    result = cli_update.run_update(
        channel="stable",
        origin="https://install.vonkforge.ai",
        apply=True,
        public_key=key,
        download=lambda url, _: objects[url],
        compatibility_observation=observation,
    )
    assert result["updated"] is True
    assert len(installed) == 1
    assert "controller" not in result
    assert "compatibility" not in result


def test_notice_owner_cannot_unlink_replacement_lock(tmp_path):
    cache = tmp_path / "notice.json"
    old = cli_update._notice_lock(cache)
    assert old is not None
    lock = cache.with_suffix(".lock")
    lock.unlink()
    new = cli_update._notice_lock(cache)
    assert new is not None
    inode = lock.stat().st_ino
    os.close(old)
    assert lock.stat().st_ino == inode
    assert cli_update._notice_lock(cache) is None
    os.close(new)
    fresh = cli_update._notice_lock(cache)
    assert fresh is not None
    os.close(fresh)


def test_signed_download_total_deadline_ends_slow_drip_and_fresh_read_works():
    stop = Event()

    class Drip(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            if self.path == "/fresh":
                self.wfile.write(b"verified-next-attempt")
                return
            for _ in range(1000):
                if stop.wait(0.03):
                    return
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except OSError:
                    return

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Drip) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        started = time.monotonic()
        try:
            with not_adopted():
                cli_update._download(base + "/slow", 1000, timeout=1)
            # The 1 s total deadline ended the 30 s drip; a per-read one would not.
            assert time.monotonic() - started < 10
            assert (
                cli_update._download(base + "/fresh", 1000, timeout=1)
                == b"verified-next-attempt"
            )
        finally:
            stop.set()
            server.shutdown()
            thread.join(timeout=30)


def _run_with_installed(tmp_path, monkeypatch, *, channel, version="other", runs=2):
    key, objects = _signed_publication(tmp_path, source_sha="b" * 40, channel=channel)
    wheel_bytes = next(value for url, value in objects.items() if url.endswith(".whl"))
    with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as archive:
        content_identity = cli_update.wheel_content_identity(archive)
    monkeypatch.setattr(
        cli_update,
        "installed_content_identity",
        lambda: content_identity,
    )
    monkeypatch.setattr(
        cli_update,
        "current_build",
        lambda: {"version": version, "source_sha": "c" * 40},
    )
    installs = []

    def install(*args, **kwargs):
        installs.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(cli_update, "_install", install)
    results = [
        cli_update.run_update(
            channel=channel,
            origin="https://install.vonkforge.ai",
            public_key=key,
            apply=True,
            download=lambda url, maximum: objects[url],
            compatibility_observation=_controller_observation,
        )
        for _ in range(runs)
    ]
    return results, installs


def test_equal_package_bytes_reuse_across_different_provenance_on_dev(
    tmp_path, monkeypatch
):
    results, installs = _run_with_installed(tmp_path, monkeypatch, channel="dev")
    assert [result["updated"] for result in results] == [False, False]
    assert installs == []


def test_stable_installs_a_different_version_with_equal_bytes(tmp_path, monkeypatch):
    results, installs = _run_with_installed(
        tmp_path, monkeypatch, channel="stable", runs=1
    )
    assert results[0]["updated"] is True
    assert len(installs) == 1


def test_stable_keeps_equal_bytes_of_the_same_version(tmp_path, monkeypatch):
    results, installs = _run_with_installed(
        tmp_path, monkeypatch, channel="stable", version="1.2.3"
    )
    assert [result["updated"] for result in results] == [False, False]
    assert installs == []


def test_a_requires_python_only_change_is_new_content():
    def wheel(requires: str) -> str | None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("cluster_profiles/a.py", "x = 1\n")
            archive.writestr("x-1.dist-info/METADATA", f"Name: x\n{requires}\n")
        with zipfile.ZipFile(buffer) as archive:
            return cli_update.wheel_content_identity(archive)

    assert wheel("Requires-Python: >=3.14") == wheel("Requires-Python: >=3.14")
    assert wheel("Requires-Python: >=3.14") != wheel("Requires-Python: >=3.15")
    assert wheel("Requires-Dist: a>=1") != wheel("Requires-Dist: a>=2")


def _script(tmp_path: Path, body: str) -> str:
    script = tmp_path / "uv"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    return str(script)


def test_an_install_that_keeps_logging_outlives_its_quiet_window(tmp_path, monkeypatch):
    """Catches the fixed 180 s install cap killing a slow install that works."""
    monkeypatch.setattr(cli_update, "_INSTALL_QUIET_SECONDS", 1.5)
    uv = _script(
        tmp_path, "for i in 1 2 3 4 5 6; do echo resolving $i; sleep 0.5; done\n"
    )
    completed = cli_update._install([uv, "tool", "install", "wheel.whl"])
    assert completed is not None
    assert completed.returncode == 0
    assert "resolving 6" in completed.stdout


def test_a_refused_install_reports_the_end_of_uvs_log(tmp_path, monkeypatch, capsys):
    uv = _script(
        tmp_path,
        "for i in $(seq 1 300); do echo DEBUG line $i; done\n"
        # The size limit cuts inside this value, after the word that marks it.
        "echo token=invented-wxyz\n"
        "printf '%01906d\\n' 0\n"
        "echo 'index https://me:hunter2@pypi.example/simple token=abc123'\n"
        "echo 'error: no matching wheel'\nexit 2\n",
    )
    key, objects = _signed_publication(tmp_path, source_sha="b" * 40)
    monkeypatch.setattr(cli_update.shutil, "which", lambda _: uv)
    monkeypatch.setattr(cli_update.time, "sleep", lambda _: None)
    run_update = cli_update.run_update
    monkeypatch.setattr(
        cli,
        "run_update",
        lambda **kwargs: run_update(
            **kwargs,
            public_key=key,
            download=lambda url, _: objects[url],
            compatibility_observation=dict,
        ),
    )
    assert cli.main(["--json", "update", "--apply"]) == 2
    document = json.loads(capsys.readouterr().out)
    assert document["error_type"] == "update"
    excerpt = document["log_excerpt"]
    assert excerpt.endswith("error: no matching wheel")
    assert len(excerpt) <= 2000
    assert "@pypi.example/simple token" in excerpt
    assert "line 1\n" not in excerpt
    assert "hunter2" not in excerpt
    assert "abc123" not in excerpt
    assert "wxyz" not in excerpt


def test_an_install_that_goes_silent_ends_as_unknown(tmp_path, monkeypatch):
    """A silent install is a stall: it is ended and reported as unknown."""
    monkeypatch.setattr(cli_update, "_INSTALL_QUIET_SECONDS", 1.0)
    uv = _script(tmp_path, "sleep 30\n")
    started = time.monotonic()
    assert cli_update._install([uv, "tool", "install", "wheel.whl"]) is None
    assert time.monotonic() - started < 10


def test_updater_installs_on_the_wheels_own_python_floor() -> None:
    def wheel(metadata: str | None) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            if metadata is not None:
                archive.writestr("x-1.dist-info/METADATA", metadata)
        return buffer.getvalue()

    assert cli_update._wheel_python_floor(wheel("Requires-Python: >=3.99\n")) == "3.99"
    running = f"{sys.version_info.major}.{sys.version_info.minor}"
    assert cli_update._wheel_python_floor(wheel(None)) == running
    assert cli_update._wheel_python_floor(wheel("Name: x\n")) == running

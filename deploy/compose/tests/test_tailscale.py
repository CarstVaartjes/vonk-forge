from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "deploy/compose"
TAILSCALE_IMAGE = "tailscale/tailscale:v1.106.3@sha256:c5566a976f36ba480daa74c8cb059eba6004e902c9998c08ab876a643ce050b4"


@pytest.fixture
def short_socket_directory():
    with tempfile.TemporaryDirectory(prefix="vk-", dir="/tmp") as directory:
        yield Path(directory)


def test_default_tailscale_image_matches_the_audited_lock() -> None:
    lock = json.loads((COMPOSE / "images.lock.json").read_text())
    source = (COMPOSE / "tailscale/compose.yaml").read_text()

    assert lock["images"]["tailscale"] == TAILSCALE_IMAGE
    assert source.count(TAILSCALE_IMAGE) == 2


DEFAULT_MAP = {
    "version": "0.0.1",
    "services": {
        "svc:vonk-forge": {"endpoints": {"tcp:443": "http://caddy:8080"}},
        "svc:vonk-forge-litellm": {"endpoints": {"tcp:443": "http://caddy:8080"}},
    },
}
DEFAULT_MAP_JSON = json.dumps(DEFAULT_MAP, separators=(",", ":"))
_UNADVERTISED_MAP_JSON = json.dumps(
    {
        "version": "0.0.1",
        "services": {
            name: {**details, "advertised": False}
            for name, details in DEFAULT_MAP["services"].items()
        },
    },
    separators=(",", ":"),
)


def _host_status(*services: str) -> str:
    mappings = {
        service: [f"100.64.0.{index}"]
        for index, service in enumerate(services, start=1)
    }
    return json.dumps(
        {
            "BackendState": "Running",
            "Self": {
                "CapMap": {"service-host": [mappings]},
                "PrimaryRoutes": [
                    f"{address}/32"
                    for addresses in mappings.values()
                    for address in addresses
                ],
            },
        },
        separators=(",", ":"),
    )


def _write_stateful_tailscale(tmp_path: Path) -> tuple[Path, Path]:
    state = tmp_path / "tailscale-state.json"
    calls = tmp_path / "tailscale-calls.log"
    fake = tmp_path / "tailscale"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys, time\n"
        "state = pathlib.Path(os.environ['TS_TEST_STATE'])\n"
        "calls = pathlib.Path(os.environ['TS_TEST_CALLS'])\n"
        "args = [arg for arg in sys.argv[1:] if not arg.startswith('--socket=')]\n"
        "with calls.open('a', encoding='utf-8') as stream:\n"
        "    stream.write(' '.join(args) + '\\n')\n"
        "def empty_state():\n"
        "    return {'config': {'version': '0.0.1', 'services': {}}, 'advertised': []}\n"
        "def load():\n"
        "    if not state.exists():\n"
        "        return empty_state()\n"
        "    return json.loads(state.read_text(encoding='utf-8'))\n"
        "def save(value):\n"
        "    temporary = state.with_name(state.name + '.' + str(os.getpid()))\n"
        "    temporary.write_text(json.dumps(value, sort_keys=True, separators=(',', ':')), encoding='utf-8')\n"
        "    temporary.replace(state)\n"
        "if args == ['status', '--json']:\n"
        "    value = load()\n"
        "    undefined = set(os.environ.get('TS_TEST_UNDEFINED', '').split())\n"
        "    mappings = {name: [f'100.64.0.{index}'] for index, name in enumerate(value['advertised'], start=1) if name not in undefined}\n"
        "    routes = [addresses[0] + '/32' for addresses in mappings.values()]\n"
        "    print(json.dumps({'BackendState': 'Running', 'Self': {'CapMap': {'service-host': [mappings]}, 'PrimaryRoutes': routes}}, separators=(',', ':')))\n"
        "elif args == ['serve', 'get-config', '--all']:\n"
        "    time.sleep(float(os.environ.get('TS_TEST_READ_DELAY', '0')))\n"
        "    value = load()\n"
        "    config = value['config']\n"
        "    for name, details in config['services'].items():\n"
        "        if name not in value['advertised']:\n"
        "            details['advertised'] = False\n"
        "    print(json.dumps(config, sort_keys=True, separators=(',', ':')))\n"
        "elif args == ['serve', 'status', '--json']:\n"
        "    time.sleep(float(os.environ.get('TS_TEST_READ_DELAY', '0')))\n"
        "    services = {name: {'TCP': {'443': {'HTTPS': True}}} for name in load()['config']['services']}\n"
        "    print(json.dumps({'Services': services}, sort_keys=True, separators=(',', ':')))\n"
        "elif args == ['serve', 'reset']:\n"
        "    value = load()\n"
        "    value['config'] = {'version': '0.0.1', 'services': {}}\n"
        "    save(value)\n"
        "elif len(args) == 3 and args[:2] == ['serve', 'drain']:\n"
        "    value = load()\n"
        "    value['advertised'] = [name for name in value['advertised'] if name != args[2]]\n"
        "    save(value)\n"
        "elif len(args) == 3 and args[:2] == ['serve', 'clear']:\n"
        "    value = load()\n"
        "    if args[2] in value['config']['services']:\n"
        "        del value['config']['services'][args[2]]\n"
        "        value['advertised'] = [name for name in value['advertised'] if name != args[2]]\n"
        "        save(value)\n"
        "    else:\n"
        "        print(f'service {args[2]} not found in serve config, nothing to clear', file=sys.stderr)\n"
        "elif len(args) == 4 and args[:3] == ['serve', 'set-config', '--all']:\n"
        "    config = json.loads(pathlib.Path(args[3]).read_text(encoding='utf-8'))\n"
        "    advertised = [name for name, details in config['services'].items() if details.get('advertised', True)]\n"
        "    for details in config['services'].values():\n"
        "        details.pop('advertised', None)\n"
        "    save({'config': config, 'advertised': sorted(advertised)})\n"
        "elif len(args) == 3 and args[:2] == ['serve', 'advertise']:\n"
        "    value = load()\n"
        "    value['advertised'] = sorted(set(value['advertised']) | {args[2]})\n"
        "    save(value)\n"
        "elif args and args[0] == 'serve' and any(arg.startswith('--service=') for arg in args):\n"
        "    service = next(arg.split('=', 1)[1] for arg in args if arg.startswith('--service='))\n"
        "    upstream = args[-1]\n"
        "    value = load()\n"
        "    value['config']['services'][service] = {'endpoints': {'tcp:443': upstream}}\n"
        "    save(value)\n"
        "    print(f'Available within your tailnet: https://{service[4:]}')\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return state, calls


def _write_logging_mktemp(tmp_path: Path) -> Path:
    allocations = tmp_path / "mktemp-allocations.log"
    fake = tmp_path / "mktemp"
    fake.write_text(
        "#!/bin/sh\n"
        'result=$(/usr/bin/mktemp "$@") || exit $?\n'
        'printf \'%s\\n\' "$result" >>"$TS_TEST_MKTEMP_ALLOCATIONS"\n'
        "printf '%s\\n' \"$result\"\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return allocations


def _write_instant_sleep(tmp_path: Path) -> Path:
    """Let the fake's state, not wall time, drive configure.sh poll loops."""
    sleeps = tmp_path / "sleep-calls.log"
    fake = tmp_path / "sleep"
    fake.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >>{os.fspath(sleeps)!r}\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return sleeps


def _wait_for_service_state(
    state: Path,
    expected: dict[str, object],
    advertised: set[str],
) -> None:
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            actual = json.loads(state.read_text(encoding="utf-8"))
            if actual == {
                "config": expected,
                "advertised": sorted(advertised),
            }:
                return
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        time.sleep(0.05)
    actual = state.read_text(encoding="utf-8") if state.exists() else "<missing>"
    pytest.fail(f"Tailscale service state did not converge: {actual}")


def test_default_gateway_reconciles_only_the_vonk_service(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    calls = tmp_path / "calls.log"
    fake = tmp_path / "tailscale"
    nc = tmp_path / "nc"
    nc.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    nc.chmod(0o755)
    expected = json.dumps(DEFAULT_MAP, separators=(",", ":"))
    host_status = _host_status("svc:vonk-forge")
    fake.write_text(
        "#!/bin/sh\n"
        f"calls={calls}\n"
        'printf \'%s\\n\' "$*" >>"$calls"\n'
        'case "$*" in\n'
        '  *"serve get-config --all"*) '
        f"printf '%s\\n' '{expected}' ;;\n"
        "  *\"serve status --json\"*) printf '%s\\n' "
        '\'{"Services":{"svc:vonk-forge":{"TCP":{"443":{"HTTPS":true}}}}}\' ;;\n'
        "  *\"status --json\"*) printf '%s\\n' "
        f"'{host_status}' ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    try:
        try:
            result = subprocess.run(
                ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
                env=os.environ
                | {
                    "PATH": f"{tmp_path}:{os.environ['PATH']}",
                    "TS_CONFIGURE_ONCE": "1",
                    "TS_SOCKET_PATH": str(socket_path),
                },
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            pytest.fail("default-only Tailscale service map did not converge")
    finally:
        daemon_socket.close()

    assert result.returncode == 0, result.stderr
    invocation_log = calls.read_text(encoding="utf-8")
    assert "serve get-config --all" in invocation_log


def test_configurator_waits_for_gateway_login_before_configuring(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    """The socket answers before the first login; `serve` then fails.

    The reconciler must keep waiting instead of dying on that failure: Docker
    marks the container unhealthy the moment it exits, which failed
    `compose up --wait` whenever the first login was slow.
    """
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    inner = tmp_path / "logged-in"
    inner.mkdir()
    state, calls = _write_stateful_tailscale(inner)
    status_calls = tmp_path / "status-calls"
    fake = tmp_path / "tailscale"
    fake.write_text(
        "#!/bin/sh\n"
        f"status_calls={os.fspath(status_calls)!r}\n"
        'case "$*" in\n'
        '  *"serve status --json"*|*"serve get-config --all"*) ;;\n'
        '  *" status --json"*) printf x >>"$status_calls" ;;\n'
        "esac\n"
        'logins=$(cat "$status_calls" 2>/dev/null || true)\n'
        'if [ "${#logins}" -le 2 ]; then\n'
        '  case "$*" in\n'
        "    *\" status --json\"*) printf '%s\\n' "
        '\'{"BackendState":"NeedsLogin","Self":{}}\'; exit 0 ;;\n'
        '    *"serve status --json"*|*"serve get-config --all"*) ;;\n'
        "    *) echo 'Logged out.' >&2; exit 1 ;;\n"
        "  esac\n"
        "fi\n"
        f'exec {os.fspath(inner / "tailscale")!r} "$@"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    _write_instant_sleep(tmp_path)
    try:
        result = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=os.environ
            | {
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "TS_CONFIGURE_ONCE": "1",
                "TS_SOCKET_PATH": str(socket_path),
                "TS_TEST_STATE": str(state),
                "TS_TEST_CALLS": str(calls),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        daemon_socket.close()

    assert result.returncode == 0, result.stderr
    assert "Logged out." not in result.stderr
    assert json.loads(state.read_text(encoding="utf-8")) == {
        "config": DEFAULT_MAP,
        "advertised": sorted(DEFAULT_MAP["services"]),
    }


def _environment() -> dict[str, str]:
    environment = os.environ.copy()
    for line in (COMPOSE / "tests/test.env").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            environment[key] = value
    return environment


def _rendered(*, environment: dict[str, str] | None = None) -> dict[str, Any]:
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(COMPOSE / "compose.yaml"),
            "config",
            "--format",
            "json",
        ],
        check=True,
        capture_output=True,
        text=True,
        env=environment or _environment(),
    )
    return json.loads(result.stdout)


def _volume_targets(service: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {volume["target"]: volume for volume in service.get("volumes", [])}


def test_gateway_is_persistent_userspace_and_unpublished() -> None:
    gateway = _rendered()["services"]["tailscale-gateway"]

    assert gateway["image"] == TAILSCALE_IMAGE
    assert gateway["read_only"] is True
    assert not gateway.get("ports")
    assert not gateway.get("devices")
    assert not gateway.get("cap_add")
    assert set(gateway["networks"]) == {
        "tailnet-control-plane",
        "tailnet-web-edge",
    }
    assert gateway["environment"] == {
        "TS_AUTH_ONCE": "true",
        "TS_CLIENT_ID": "file:/run/vonk-tailscale-oauth/tailscale-oauth-client-id",
        "TS_EXTRA_ARGS": "--advertise-tags=tag:vonk-gateway",
        "TS_HOSTNAME": "vonk-forge-gateway",
        "TS_NO_LOGS_NO_SUPPORT": "true",
        "TS_SOCKET": "/var/run/tailscale/tailscaled.sock",
        "TS_STATE_DIR": "/var/lib/tailscale",
        "TS_USERSPACE": "true",
    }
    assert gateway["command"][:3] == ["/bin/sh", "-eu", "-c"]
    bootstrap = gateway["command"][3]
    # A production gateway is durable: it survives long offline periods.
    assert "printf '?ephemeral=false&preauthorized=true'" in bootstrap
    assert "TS_CLIENT_SECRET=file:/tmp/tailscale-oauth-client-secret" in bootstrap
    assert "exec env" in bootstrap
    assert "tr -d '\\r\\n'" in bootstrap
    assert "echo" not in bootstrap
    volumes = _volume_targets(gateway)
    assert volumes["/var/lib/tailscale"]["type"] == "volume"
    assert volumes["/var/run/tailscale"]["type"] == "volume"
    # runtime-init's root-owned copy: no host secret file, no group_add.
    assert volumes["/run/vonk-tailscale-oauth"]["type"] == "volume"
    assert volumes["/run/vonk-tailscale-oauth"]["read_only"] is True
    assert not gateway.get("secrets")
    assert not gateway.get("group_add")


def test_configurator_has_no_profile_dependency() -> None:
    environment = _environment()
    environment["COMPOSE_PROFILES"] = "secure-remote"
    configurator = _rendered(environment=environment)["services"][
        "tailscale-configurator"
    ]

    assert configurator["image"] == TAILSCALE_IMAGE
    assert configurator["network_mode"] == "service:tailscale-gateway"
    assert configurator["read_only"] is True
    assert not configurator.get("ports")
    assert not configurator.get("networks")
    assert not configurator.get("devices")
    assert not configurator.get("cap_add")
    volumes = _volume_targets(configurator)
    assert volumes["/var/run/tailscale"]["type"] == "volume"
    assert volumes["/run/vonk-runtime-assets"]["read_only"] is True
    assert not configurator.get("secrets")
    assert configurator["restart"] == "unless-stopped"
    assert not configurator.get("environment")
    assert configurator["depends_on"] == {
        "caddy": {"condition": "service_started", "required": True, "restart": True},
        "runtime-init": {
            "condition": "service_healthy",
            "required": False,
            "restart": True,
        },
        "tailscale-gateway": {
            "condition": "service_started",
            "required": True,
            "restart": True,
        },
    }


def test_service_map_and_configurator_are_exact_https_and_fail_closed() -> None:
    script = COMPOSE / "tailscale/configure.sh"
    subprocess.run(["/bin/sh", "-n", script], check=True)
    text = script.read_text()

    assert "serve set-config --all" in text
    for command in (
        '--service="${control_service}" --https=443 http://caddy:8080',
        'serve advertise "${control_service}"',
    ):
        assert command in text
    assert "serve get-config --all" in text
    assert "serve reset" not in text
    assert "VONK_TAILSCALE_CONTROL_SERVICE:-svc:vonk-forge" in text
    assert "validate_service_name" in text
    assert text.count('HTTPS\\":true') >= 1
    assert '"HTTP":true' in text
    assert "120" in text
    assert "extract_json_array service-host" in text
    assert "PrimaryRoutes" in text
    assert "grant tag:vonk-gateway TCP 443 access" in text
    assert "tailscale-service-hosts.compact" in text
    assert '"services/vonk-forge"' not in text
    health = text.split('if [ "${TS_HEALTHCHECK_ONLY:-0}" = "1" ]; then', 1)[1].split(
        "\nfi", 1
    )[0]
    assert "serve_is_exact" in health
    for forbidden in ("svc:*", "svc:ai-devbox", "tcp:22", "--tcp=22"):
        assert forbidden not in text


def test_configurator_uses_distinct_overridden_service_names(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    state, calls = _write_stateful_tailscale(tmp_path)
    nc = tmp_path / "nc"
    nc.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    nc.chmod(0o755)
    try:
        result = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=os.environ
            | {
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "TS_CONFIGURE_ONCE": "1",
                "TS_SOCKET_PATH": str(socket_path),
                "TS_TEST_STATE": str(state),
                "TS_TEST_CALLS": str(calls),
                "VONK_TAILSCALE_CONTROL_SERVICE": "svc:vonk-forge-acceptance",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        daemon_socket.close()

    assert result.returncode == 0, result.stderr
    assert json.loads(state.read_text(encoding="utf-8")) == {
        "config": {
            "version": "0.0.1",
            "services": {
                service: {"endpoints": {"tcp:443": "http://caddy:8080"}}
                for service in (
                    "svc:vonk-forge-acceptance",
                    "svc:vonk-forge-acceptance-litellm",
                )
            },
        },
        "advertised": [
            "svc:vonk-forge-acceptance",
            "svc:vonk-forge-acceptance-litellm",
        ],
    }
    invocations = calls.read_text(encoding="utf-8")
    assert "--service=svc:vonk-forge-acceptance" in invocations


def test_undefined_litellm_service_leaves_the_control_service_healthy(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    """The owner may not have defined the LiteLLM UI Service in the tailnet.

    Its advertisement then stays pending (no service-host mapping); the
    control Service must still configure, pass its healthcheck, and the
    LiteLLM Service must still be served and advertised for later approval.
    """
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    state, calls = _write_stateful_tailscale(tmp_path)
    environment = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "TS_SOCKET_PATH": str(socket_path),
        "TS_TEST_STATE": str(state),
        "TS_TEST_CALLS": str(calls),
        "TS_TEST_UNDEFINED": "svc:vonk-forge-litellm",
    }
    try:
        configured = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=environment | {"TS_CONFIGURE_ONCE": "1"},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        health = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=environment | {"TS_HEALTHCHECK_ONLY": "1"},
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        daemon_socket.close()

    assert configured.returncode == 0, configured.stderr
    assert health.returncode == 0, health.stderr
    assert json.loads(state.read_text(encoding="utf-8")) == {
        "config": DEFAULT_MAP,
        "advertised": sorted(DEFAULT_MAP["services"]),
    }


@pytest.mark.parametrize(
    "environment",
    [
        {"VONK_TAILSCALE_CONTROL_SERVICE": "svc:Uppercase"},
    ],
)
def test_configurator_rejects_invalid_or_duplicate_service_names(
    environment: dict[str, str],
) -> None:
    result = subprocess.run(
        ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
        env=os.environ | environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 64
    assert "Tailscale Service names" in result.stderr


def test_unapproved_advertisement_does_not_claim_service_host_readiness(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    fake = tmp_path / "tailscale"
    fake.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  *\"status --json\"*) printf '%s\\n' "
        '\'{"BackendState":"Running","Self":{"AdvertisedServices":["svc:vonk-forge"],"CapMap":{"service-host":[{}],"services/vonk-forge":[{}]},"PrimaryRoutes":["100.64.0.10/32"]}}\' ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    try:
        result = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=os.environ
            | {
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "TS_HEALTHCHECK_ONLY": "1",
                "TS_SOCKET_PATH": str(socket_path),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        daemon_socket.close()

    assert result.returncode != 0


def test_service_host_mapping_without_primary_routes_is_healthy(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    fake = tmp_path / "tailscale"
    fake.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  *\"serve status --json\"*) printf '%s\\n' "
        '\'{"Services":{"svc:vonk-forge":{"TCP":{"443":{"HTTPS":true}}}}}\' ;;\n'
        "  *\"serve get-config --all\"*) printf '%s\\n' "
        f"'{DEFAULT_MAP_JSON}' ;;\n"
        "  *\"status --json\"*) printf '%s\\n' "
        '\'{"BackendState":"Running","Self":{"CapMap":{"service-host":[{"svc:vonk-forge":["100.64.0.10"]}]},"PrimaryRoutes":[]}}\' ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    try:
        result = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=os.environ
            | {
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "TS_HEALTHCHECK_ONLY": "1",
                "TS_SOCKET_PATH": str(socket_path),
                "TS_REQUIRE_PRIMARY_ROUTES": "0",
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        daemon_socket.close()

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("require_service_host", "ephemeral", "expected_returncode"),
    [("0", "true", 0), ("1", "false", 1)],
)
def test_pending_advertisement_is_acceptance_only(
    tmp_path: Path,
    short_socket_directory: Path,
    require_service_host: str,
    ephemeral: str,
    expected_returncode: int,
) -> None:
    """Only ephemeral no-client acceptance may ignore advertised=false."""
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    fake = tmp_path / "tailscale"
    fake.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  *\"serve status --json\"*) printf '%s\\n' "
        '\'{"Services":{"svc:vonk-forge":{"TCP":{"443":{"HTTPS":true}}}}}\' ;;\n'
        "  *\"serve get-config --all\"*) printf '%s\\n' "
        f"'{_UNADVERTISED_MAP_JSON}' ;;\n"
        "  *\"status --json\"*) printf '%s\\n' "
        '\'{"BackendState":"Running","Self":{"CapMap":{"service-host":[{"svc:vonk-forge":["100.64.0.10"]}]},"PrimaryRoutes":["100.64.0.10/32"]}}\' ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    try:
        result = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=os.environ
            | {
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "TS_HEALTHCHECK_ONLY": "1",
                "TS_SOCKET_PATH": str(socket_path),
                "TS_REQUIRE_SERVICE_HOST": require_service_host,
                "VONK_TAILSCALE_EPHEMERAL": ephemeral,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        daemon_socket.close()

    assert result.returncode == expected_returncode, result.stderr


@pytest.mark.parametrize(
    ("require_service_host", "ephemeral", "expected_returncode"),
    [("0", "true", 0), ("1", "false", 1), ("0", "false", 64)],
)
def test_empty_pending_service_map_is_ephemeral_acceptance_only(
    tmp_path: Path,
    short_socket_directory: Path,
    require_service_host: str,
    ephemeral: str,
    expected_returncode: int,
) -> None:
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    fake = tmp_path / "tailscale"
    fake.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  *\"serve status --json\"*) printf '%s\\n' '{}' ;;\n"
        "  *\"serve get-config --all\"*) printf '%s\\n' "
        '\'{"version":"0.0.1"}\' ;;\n'
        "  *\"status --json\"*) printf '%s\\n' "
        '\'{"BackendState":"Running","Self":{"CapMap":{},"PrimaryRoutes":[]}}\' ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    try:
        result = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=os.environ
            | {
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "TS_HEALTHCHECK_ONLY": "1",
                "TS_SOCKET_PATH": str(socket_path),
                "TS_REQUIRE_SERVICE_HOST": require_service_host,
                "VONK_TAILSCALE_EPHEMERAL": ephemeral,
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        daemon_socket.close()

    assert result.returncode == expected_returncode, result.stderr


def test_service_host_bypass_requires_ephemeral_gateway() -> None:
    result = subprocess.run(
        ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
        env=os.environ
        | {
            "TS_REQUIRE_SERVICE_HOST": "0",
            "VONK_TAILSCALE_EPHEMERAL": "false",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 64
    assert "limited to ephemeral acceptance" in result.stderr


def test_configurator_re_advertises_pending_service_host(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    repaired = tmp_path / "repaired"
    fake = tmp_path / "tailscale"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        f"repaired = pathlib.Path({os.fspath(repaired)!r})\n"
        "args = [value for value in sys.argv[1:] if not value.startswith('--socket=')]\n"
        "if args == ['status', '--json']:\n"
        "    mappings = {'svc:vonk-forge': ['100.64.0.10']} if repaired.exists() else {}\n"
        "    routes = ['100.64.0.10/32'] if repaired.exists() else []\n"
        "    print(json.dumps({'BackendState': 'Running', 'Self': {'CapMap': {'service-host': [mappings]}, 'PrimaryRoutes': routes}}, separators=(',', ':')))\n"
        "elif args == ['serve', 'status', '--json']:\n"
        "    print(json.dumps({'Services': {'svc:vonk-forge': {'TCP': {'443': {'HTTPS': True}}}}}, separators=(',', ':')))\n"
        "elif args == ['serve', 'get-config', '--all']:\n"
        f"    print({json.dumps(DEFAULT_MAP, separators=(',', ':'))!r})\n"
        "elif args == ['serve', 'advertise', 'svc:vonk-forge']:\n"
        "    repaired.touch()\n"
        "elif args[:3] == ['serve', 'set-config', '--all']:\n"
        "    repaired.touch()\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    sleeps = _write_instant_sleep(tmp_path)
    try:
        result = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=os.environ
            | {
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "TS_CONFIGURE_ONCE": "1",
                "TS_SOCKET_PATH": str(socket_path),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        daemon_socket.close()

    assert result.returncode == 0, result.stderr
    assert repaired.is_file()
    # One route poll: repair, then the next pass observes the active route.
    assert sleeps.read_text(encoding="utf-8").splitlines() == ["2"]


def test_configurator_replaces_exact_map_for_stale_primary_route(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    repaired = tmp_path / "repaired"
    fake = tmp_path / "tailscale"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        f"repaired = pathlib.Path({os.fspath(repaired)!r})\n"
        "args = [value for value in sys.argv[1:] if not value.startswith('--socket=')]\n"
        "if args == ['status', '--json']:\n"
        "    routes = ['100.64.0.10/32'] if repaired.exists() else []\n"
        "    print(json.dumps({'BackendState': 'Running', 'Self': {'CapMap': {'service-host': [{'svc:vonk-forge': ['100.64.0.10']}]}, 'PrimaryRoutes': routes}}, separators=(',', ':')))\n"
        "elif args == ['serve', 'status', '--json']:\n"
        "    print(json.dumps({'Services': {'svc:vonk-forge': {'TCP': {'443': {'HTTPS': True}}}}}, separators=(',', ':')))\n"
        "elif args == ['serve', 'get-config', '--all']:\n"
        f"    print({json.dumps(DEFAULT_MAP, separators=(',', ':'))!r})\n"
        "elif args == ['serve', 'drain', 'svc:vonk-forge']:\n"
        "    pass\n"
        "elif args == ['serve', 'advertise', 'svc:vonk-forge']:\n"
        "    pass\n"
        "elif args[:3] == ['serve', '--service=svc:vonk-forge', '--https=443']:\n"
        "    repaired.touch()\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    sleeps = _write_instant_sleep(tmp_path)
    try:
        result = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=os.environ
            | {
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "TS_CONFIGURE_ONCE": "1",
                "TS_SOCKET_PATH": str(socket_path),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    finally:
        daemon_socket.close()

    assert result.returncode == 0, result.stderr
    assert repaired.is_file()
    # One route poll: repair, then the next pass observes the active route.
    assert sleeps.read_text(encoding="utf-8").splitlines() == ["2"]


def test_configurator_repairs_plaintext_or_extra_service_map(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    log = tmp_path / "calls.log"
    repaired = tmp_path / "repaired"
    status_checks = tmp_path / "status-checks"
    fake = tmp_path / "tailscale"
    nc = tmp_path / "nc"
    nc.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    nc.chmod(0o755)
    healthy_status = json.dumps(
        {
            "Services": {
                service: {"TCP": {"443": {"HTTPS": True}}}
                for service in DEFAULT_MAP["services"]
            }
        },
        separators=(",", ":"),
    )
    host_status = _host_status("svc:vonk-forge")
    fake.write_text(
        "#!/bin/sh\n"
        f"log={log}\n"
        f"repaired={repaired}\n"
        f"status_checks={status_checks}\n"
        'case "$*" in\n'
        '  *"serve get-config --all"*)\n'
        "    if [ -f \"$repaired\" ]; then printf '%s\\n' "
        f"'{DEFAULT_MAP_JSON}'; "
        'else printf \'%s\\n\' \'{"version":"0.0.1","services":{"svc:extra":{"endpoints":{"tcp:99":"tcp://unexpected:99"}}}}\'; fi ;;\n'
        '  *"serve status --json"*)\n'
        '    if [ -f "$repaired" ]; then count=0; '
        '[ ! -f "$status_checks" ] || count=$(cat "$status_checks"); '
        'count=$((count + 1)); printf \'%s\\n\' "$count" >"$status_checks"; '
        f"if [ \"$count\" -le 2 ]; then printf '%s\\n' '{{\"Services\":{{}}}}'; else printf '%s\\n' '{healthy_status}'; fi; "
        'else printf \'%s\\n\' \'{"Services":{"svc:vonk-forge":{"TCP":{"443":{"HTTP":true}}}}}\'; fi ;;\n'
        '  *"--service=svc:vonk-forge --https=443 http://caddy:8080"*)\n'
        '    printf \'%s\\n\' "$*" >>"$log"; touch "$repaired" ;;\n'
        f"  *\"status --json\"*) printf '%s\\n' '{host_status}' ;;\n"
        '  *) printf \'%s\\n\' "$*" >>"$log" ;;\n'
        "esac\n"
    )
    fake.chmod(0o755)
    try:
        result = subprocess.run(
            ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
            env=os.environ
            | {
                "PATH": f"{tmp_path}:{os.environ['PATH']}",
                "TS_CONFIGURE_ONCE": "1",
                "TS_SOCKET_PATH": str(socket_path),
            },
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        daemon_socket.close()

    assert result.returncode == 0, result.stderr
    calls = log.read_text()
    for command in (
        "--service=svc:vonk-forge --https=443 http://caddy:8080",
        "serve set-config --all",
    ):
        assert command in calls
    assert "serve reset" not in calls


def test_reconciler_withdraws_services_at_once_during_its_interval_sleep(
    tmp_path: Path, short_socket_directory: Path
) -> None:
    """A TERM during the (long) reconcile sleep runs the withdrawal trap now.

    A foreground sleep defers the trap until it ends, which is past Docker's
    10 s grace for this container, so the services were never withdrawn.
    """
    socket_path = short_socket_directory / "tailscaled.sock"
    daemon_socket = socket.socket(socket.AF_UNIX)
    daemon_socket.bind(str(socket_path))
    state, calls = _write_stateful_tailscale(tmp_path)
    # Signals that the reconciler sits in its interval sleep.
    sleeping = tmp_path / "interval-sleep-started"
    real_sleep = shutil.which("sleep")
    fake = tmp_path / "sleep"
    fake.write_text(
        f'#!/bin/sh\n[ "$1" = 600 ] && : >{os.fspath(sleeping)!r}\nexec {real_sleep!r} "$@"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    reconciler = subprocess.Popen(
        ["/bin/sh", COMPOSE / "tailscale/configure.sh"],
        env=os.environ
        | {
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "TS_SOCKET_PATH": str(socket_path),
            "TS_RECONCILE_INTERVAL_SECONDS": "600",
            "TS_TEST_STATE": str(state),
            "TS_TEST_CALLS": str(calls),
        },
        # The detached sleep would keep inherited pipes open.
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        _wait_for_service_state(state, DEFAULT_MAP, set(DEFAULT_MAP["services"]))
        deadline = time.monotonic() + 120
        while not sleeping.exists():
            assert reconciler.poll() is None, "the reconciler exited early"
            assert time.monotonic() < deadline, "the reconciler never slept"
            time.sleep(0.05)
        reconciler.terminate()
        # Only a hang guard: the exit follows the trap, not a clock.
        assert reconciler.wait(timeout=120) == 0
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(reconciler.pid, signal.SIGKILL)
        daemon_socket.close()
    assert json.loads(state.read_text(encoding="utf-8"))["advertised"] == []


def test_healthcheck_mode_cannot_register_service_withdrawal_trap() -> None:
    text = (COMPOSE / "tailscale/configure.sh").read_text()
    healthcheck = text.index('if [ "${TS_HEALTHCHECK_ONLY:-0}" = "1" ]; then')
    healthcheck_exit = text.index("\nfi", healthcheck)
    shutdown_trap = text.index("trap shutdown_services 1 2 15")

    assert healthcheck < healthcheck_exit < shutdown_trap


def test_grants_example_is_exact_service_least_privilege() -> None:
    policy = json.loads((COMPOSE / "tailscale/grants.example.hujson").read_text())

    assert policy["tagOwners"] == {"tag:vonk-gateway": ["autogroup:admin"]}
    assert policy["acls"] == []
    assert policy["grants"] == [
        {
            "src": ["autogroup:admin"],
            "dst": list(DEFAULT_MAP["services"]),
            "ip": ["tcp:443"],
        },
        {
            "src": ["tag:vonk-gateway"],
            "dst": list(DEFAULT_MAP["services"]),
            "ip": ["tcp:443"],
        },
    ]
    assert policy["autoApprovers"] == {
        "services": {
            service: ["tag:vonk-gateway"] for service in DEFAULT_MAP["services"]
        }
    }
    assert policy["tests"] == [
        {
            "src": "tag:vonk-gateway",
            "accept": [f"{service}:443" for service in DEFAULT_MAP["services"]],
        },
    ]
    rendered = json.dumps(policy)
    for forbidden in ("svc:*", "svc:ai-devbox", "tcp:22", "tskey-"):
        assert forbidden not in rendered.lower()

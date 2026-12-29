"""LiteLLM's bounded graceful shutdown flag is patched into the pinned image."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PATCH = ROOT / "deploy/compose/litellm/patch-timeout-graceful-shutdown.py"

FIXTURE = """@click.option(
    "--keepalive_timeout",
    default=None,
)
@click.command()
def run_server(
    keepalive_timeout,
    timeout_worker_healthcheck,
    max_requests_before_restart,
):
    pass


class ProxyInitializationHelpers:
    @staticmethod
    def get_default_unvicorn_init_args(
        host: str,
        port: int,
        log_config: str | None = None,
        keepalive_timeout: int | None = None,
        timeout_worker_healthcheck: int | None = None,
    ) -> dict:
        return uvicorn_args

    _get_default_unvicorn_init_args = get_default_unvicorn_init_args


def launch():
    if True:
        uvicorn_args = ProxyInitializationHelpers.get_default_unvicorn_init_args(
            host=host,
            port=port,
            log_config=log_config,
            keepalive_timeout=keepalive_timeout,
            timeout_worker_healthcheck=(timeout_worker_healthcheck if running_uvicorn else None),
        )
"""


def test_graceful_shutdown_patch_adds_and_forwards_the_cli_option(
    tmp_path: Path,
) -> None:
    module = tmp_path / "proxy_cli.py"
    module.write_text(FIXTURE, encoding="utf-8")

    runpy.run_path(str(PATCH))["patch"](module)
    patched = module.read_text(encoding="utf-8")
    compile(patched, str(module), "exec")

    assert '"--timeout-graceful-shutdown"' in patched
    assert "    timeout_graceful_shutdown,\n" in patched
    assert (
        '        uvicorn_args["timeout_graceful_shutdown"] = timeout_graceful_shutdown'
        in patched
    )
    assert (
        "            timeout_graceful_shutdown=timeout_graceful_shutdown,\n" in patched
    )


def test_graceful_shutdown_patch_fails_closed_on_changed_layout(
    tmp_path: Path,
) -> None:
    module = tmp_path / "proxy_cli.py"
    original = FIXTURE.replace("timeout_worker_healthcheck,\n", "", 1)
    module.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="layout changed"):
        runpy.run_path(str(PATCH))["patch"](module)
    assert module.read_text(encoding="utf-8") == original


def test_litellm_image_applies_the_graceful_shutdown_patch() -> None:
    dockerfile = (ROOT / "deploy/compose/litellm/Dockerfile").read_text(
        encoding="utf-8"
    )

    assert (
        "COPY --chmod=0444 deploy/compose/litellm/patch-timeout-graceful-shutdown.py "
        "/opt/vonk-litellm/patch-timeout-graceful-shutdown.py" in dockerfile
    )
    assert (
        "RUN python /opt/vonk-litellm/patch-timeout-graceful-shutdown.py" in dockerfile
    )

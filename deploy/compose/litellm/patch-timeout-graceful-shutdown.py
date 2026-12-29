"""Expose uvicorn's bounded graceful shutdown timeout on the LiteLLM CLI.

LiteLLM 1.106.7 has no option for uvicorn's ``timeout_graceful_shutdown``, so
the proxy drains in-flight requests until the supervisor's kill deadline. Add
one flag and forward it into uvicorn's configuration. Fail the image build if
the pinned proxy CLI layout changes.
"""

from __future__ import annotations

from pathlib import Path

_GRACEFUL_OPTION = (
    "@click.option(\n"
    '    "--timeout-graceful-shutdown",\n'
    "    default=None,\n"
    "    type=int,\n"
    "    help=(\n"
    '        "Set the uvicorn graceful shutdown timeout in seconds "\n'
    '        "(uvicorn timeout_graceful_shutdown parameter)."\n'
    "    ),\n"
    '    envvar="TIMEOUT_GRACEFUL_SHUTDOWN",\n'
    ")\n"
)

REPLACEMENTS = (
    (
        '@click.option(\n    "--keepalive_timeout",',
        _GRACEFUL_OPTION + '@click.option(\n    "--keepalive_timeout",',
    ),
    (
        (
            "    def get_default_unvicorn_init_args(\n"
            "        host: str,\n"
            "        port: int,\n"
            "        log_config: str | None = None,\n"
            "        keepalive_timeout: int | None = None,\n"
            "        timeout_worker_healthcheck: int | None = None,\n"
            "    ) -> dict:"
        ),
        (
            "    def get_default_unvicorn_init_args(\n"
            "        host: str,\n"
            "        port: int,\n"
            "        log_config: str | None = None,\n"
            "        keepalive_timeout: int | None = None,\n"
            "        timeout_worker_healthcheck: int | None = None,\n"
            "        timeout_graceful_shutdown: int | None = None,\n"
            "    ) -> dict:"
        ),
    ),
    (
        (
            "        return uvicorn_args\n"
            "\n"
            "    _get_default_unvicorn_init_args = get_default_unvicorn_init_args"
        ),
        (
            "        if timeout_graceful_shutdown is not None:\n"
            '            uvicorn_args["timeout_graceful_shutdown"] = timeout_graceful_shutdown\n'
            "        return uvicorn_args\n"
            "\n"
            "    _get_default_unvicorn_init_args = get_default_unvicorn_init_args"
        ),
    ),
    (
        (
            "    keepalive_timeout,\n"
            "    timeout_worker_healthcheck,\n"
            "    max_requests_before_restart,"
        ),
        (
            "    keepalive_timeout,\n"
            "    timeout_worker_healthcheck,\n"
            "    timeout_graceful_shutdown,\n"
            "    max_requests_before_restart,"
        ),
    ),
    (
        (
            "            keepalive_timeout=keepalive_timeout,\n"
            "            timeout_worker_healthcheck=(timeout_worker_healthcheck if running_uvicorn else None),\n"
            "        )"
        ),
        (
            "            keepalive_timeout=keepalive_timeout,\n"
            "            timeout_worker_healthcheck=(timeout_worker_healthcheck if running_uvicorn else None),\n"
            "            timeout_graceful_shutdown=timeout_graceful_shutdown,\n"
            "        )"
        ),
    ),
)


def patch(path: Path) -> None:
    source = path.read_text()
    patched = source
    for anchor, replacement in REPLACEMENTS:
        if patched.count(anchor) != 1:
            raise ValueError(
                "pinned LiteLLM proxy CLI layout changed; review the graceful "
                "shutdown patch"
            )
        patched = patched.replace(anchor, replacement, 1)
    path.write_text(patched)


if __name__ == "__main__":
    import importlib.util

    spec = importlib.util.find_spec("litellm.proxy.proxy_cli")
    if spec is None or spec.origin is None:
        raise RuntimeError("pinned LiteLLM proxy CLI module is absent")
    patch(Path(spec.origin))

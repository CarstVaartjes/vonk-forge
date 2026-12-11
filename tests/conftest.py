"""Repository suite configuration.

Prerequisite markers and their skip-locally/fail-in-CI policy live in
tools/pytest_prereqs.py, the per-test time budget in tools/pytest_budget.py;
both are shared with the Controller and Compose suites.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tools import pytest_budget, pytest_prereqs
from tools.generated_contracts import prepare_generated_contracts

prepare_generated_contracts()


def pytest_addoption(
    parser: pytest.Parser, pluginmanager: pytest.PytestPluginManager
) -> None:
    pytest_budget.register(pluginmanager)
    pytest_prereqs.register(pluginmanager)


@pytest.fixture(scope="session", autouse=True)
def hermetic_git_config() -> Iterator[None]:
    """Keep a developer's global git config out of throwaway test repositories.

    Tests that ``git init`` a temporary repository must behave the same on a
    laptop as in CI. Without this, global settings such as ``commit.gpgsign``,
    ``tag.gpgsign``, hooks, or ``init.defaultBranch`` leak into fixtures and
    turn an environment preference into a test error.
    """

    overrides = {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    previous = {name: os.environ.get(name) for name in overrides}
    os.environ.update(overrides)
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


@pytest.fixture(scope="session")
def control_schema() -> Callable[..., dict[str, object]]:
    """Build each Controller OpenAPI document once per session.

    ``scripts/dev/generate-control-clients`` builds the document by importing the
    whole Controller app, which is slow on a loaded runner.
    """

    path = Path(__file__).resolve().parents[1] / "scripts/dev/generate-control-clients"
    loader = importlib.machinery.SourceFileLoader("generate_control_clients", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    built: dict[bool, dict[str, object]] = {}

    def schema(*, include_browser_auth: bool) -> dict[str, object]:
        if include_browser_auth not in built:
            built[include_browser_auth] = module._schema(
                include_browser_auth=include_browser_auth
            )
        return built[include_browser_auth]

    return schema


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Name the host prerequisites of the shell suites driven by one module."""

    for item in items:
        if Path(str(item.fspath)).name != "test_shell_suites.py":
            continue
        if "systemd" in item.nodeid:
            item.add_marker(pytest.mark.needs_systemd)

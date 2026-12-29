"""Timing overruns are reported without failing or rerunning tests."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tools import pytest_budget
from tools.pytest_budget import (
    MAX_CALIBRATION,
    calibration_factor,
)

OVERRUN_PROPERTY = "vonk-test-budget-overrun"


@pytest.fixture(autouse=True)
def _isolate_plugin_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pytest_budget, "_OVERRUNS", {})
    monkeypatch.setattr(pytest_budget._SharedSetup, "depth", 0)
    monkeypatch.setattr(pytest_budget._SharedSetup, "seconds", 0.0)


class FakeConfig:
    def __init__(self, *, scale: float, enforced: str | None = None) -> None:
        self.options: dict[str, Any] = {
            "--test-budget-scale": scale,
            "--test-budget-enforce": enforced,
        }
        self.stash = pytest.Stash()
        self.marker_lines: list[tuple[str, str]] = []

    def getoption(self, name: str, default: Any = None) -> Any:
        return self.options.get(name, default)

    def addinivalue_line(self, name: str, line: str) -> None:
        self.marker_lines.append((name, line))


class FakeMarker:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs


class FakeItem:
    def __init__(
        self,
        config: FakeConfig,
        path: Path,
        *,
        name: str = "test_sleeps",
        originalname: str | None = None,
        marker: FakeMarker | None = None,
    ) -> None:
        self.config = config
        self.path = path
        self.name = name
        self.originalname = originalname or name.partition("[")[0]
        self.nodeid = f"{path.name}::{name}"
        self.marker = marker
        self.stash = pytest.Stash()
        self.user_properties: list[tuple[str, str]] = []

    def get_closest_marker(self, name: str) -> FakeMarker | None:
        return self.marker if name == "slow" else None


class FakeReport:
    def __init__(self, item: FakeItem, when: str, duration: float) -> None:
        self.nodeid = item.nodeid
        self.when = when
        self.duration = duration
        self.outcome = "passed"
        self.user_properties: list[tuple[str, str]] = []
        self.longrepr: str | None = None

    @property
    def passed(self) -> bool:
        return self.outcome == "passed"


class FakeTerminalReporter:
    def __init__(self) -> None:
        self.sections: list[str] = []
        self.messages: list[str] = []

    def section(self, name: str) -> None:
        self.sections.append(name)

    def line(self, text: str) -> None:
        self.messages.append(text)


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    *,
    scale: float = 0.01,
    calibration: str = "1",
    enforced: str | None = None,
) -> FakeConfig:
    monkeypatch.setenv(pytest_budget.CALIBRATION_ENV, calibration)
    config = FakeConfig(scale=scale, enforced=enforced)
    pytest_budget.pytest_configure(cast(Any, config))
    pytest_budget._SharedSetup.depth = 0
    pytest_budget._SharedSetup.seconds = 0.0
    return config


def _makereport(item: FakeItem, report: FakeReport) -> FakeReport:
    hook = pytest_budget.pytest_runtest_makereport(cast(Any, item))
    next(hook)
    try:
        hook.send(cast(Any, report))
    except StopIteration as finished:
        result = finished.value
    else:
        raise AssertionError("makereport hook did not return the report")
    assert isinstance(result, FakeReport)
    return result


def _measure(item: FakeItem, duration: float) -> FakeReport:
    _makereport(item, FakeReport(item, "setup", 0.0))
    report = _makereport(item, FakeReport(item, "call", duration))
    pytest_budget.pytest_runtest_logreport(cast(Any, report))
    return report


def _overrun_message(item: FakeItem) -> str:
    assert len(item.user_properties) == 1
    name, message = item.user_properties[0]
    assert name == OVERRUN_PROPERTY
    return message


@pytest.mark.parametrize("duration", [0.3, 100.0])
def test_an_overrun_is_reported_without_failure_or_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duration: float
) -> None:
    """Catches failing even a large overrun or reporting it more than once."""

    config = _configure(monkeypatch)
    item = FakeItem(config, tmp_path / "test_sleep.py")
    report = _measure(item, duration)

    assert report.passed
    assert report.outcome == "passed"
    assert len(item.user_properties) == 1
    message = _overrun_message(item)
    assert "test took" in message
    assert "over its 0.1s budget" in message
    assert report.user_properties == item.user_properties
    assert {item.nodeid: message} == pytest_budget._OVERRUNS

    terminal = FakeTerminalReporter()
    pytest_budget.pytest_terminal_summary(cast(Any, terminal))
    assert terminal.sections == ["slow tests"]
    assert terminal.messages == [f"{item.nodeid}: {message}"]


def test_the_runner_calibration_scales_reporting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches reporting an overrun against an unscaled threshold."""

    unscaled = _configure(monkeypatch, calibration="1")
    unscaled_item = FakeItem(unscaled, tmp_path / "test_sleep.py")
    _measure(unscaled_item, 0.3)
    assert "over its 0.1s budget" in _overrun_message(unscaled_item)

    scaled = _configure(monkeypatch, calibration="4")
    scaled_item = FakeItem(scaled, tmp_path / "test_sleep.py")
    scaled_report = _measure(scaled_item, 0.3)
    assert scaled_report.passed
    assert scaled_report.user_properties == []
    assert scaled_item.user_properties == []
    assert pytest_budget._OVERRUNS == {}


def test_slow_marker_raises_the_reporting_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches dropping slow marker registration or ignoring its threshold."""

    config = _configure(monkeypatch)
    item = FakeItem(
        config,
        tmp_path / "test_sleep.py",
        marker=FakeMarker(40),
    )
    assert pytest_budget.budget_seconds(cast(Any, item)) == 40
    report = _measure(item, 0.3)
    assert report.passed
    assert item.user_properties == []
    assert report.user_properties == []
    assert any(
        name == "markers" and "slow(seconds)" in line
        for name, line in config.marker_lines
    )


def test_calibration_factor_follows_the_measured_speed() -> None:
    reference = 0.01
    assert calibration_factor(0.01, reference) == 1.0
    assert calibration_factor(0.03, reference) == pytest.approx(3.0)
    # A faster machine never tightens a budget; a hopeless one is capped.
    assert calibration_factor(0.001, reference) == 1.0
    assert calibration_factor(10.0, reference) == MAX_CALIBRATION


def test_the_benchmark_uses_median_wall_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CPU time or the fastest sample hides contention on a loaded runner."""
    measured = iter([0.0, 0.1, 1.0, 1.8, 2.0, 2.5])
    workloads: list[int] = []
    monkeypatch.setattr(pytest_budget.time, "perf_counter", lambda: next(measured))
    monkeypatch.setattr(
        pytest_budget, "_benchmark_workload", lambda: workloads.append(1)
    )
    assert pytest_budget.benchmark_seconds() == pytest.approx(0.5)
    assert len(workloads) == 3


def test_shared_fixture_setup_is_excluded_from_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A one-off session fixture setup is not charged to the first test."""

    config = _configure(monkeypatch)
    item = FakeItem(config, tmp_path / "test_sleep.py")
    measured = iter([0.0, 5.0])
    monkeypatch.setattr(pytest_budget.time, "perf_counter", lambda: next(measured))
    hook = pytest_budget.pytest_fixture_setup(
        cast(Any, SimpleNamespace(scope="session"))
    )
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(None)
    # The setup report includes the shared fixture; subtracting it leaves the
    # test's own setup below the 0.1s budget.
    setup_report = _makereport(item, FakeReport(item, "setup", 5.05))
    assert setup_report.passed
    call_report = _makereport(item, FakeReport(item, "call", 0.04))
    assert call_report.passed
    assert call_report.user_properties == []
    assert item.user_properties == []


def test_a_listed_test_fails_its_overrun_while_an_unlisted_one_only_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches enforcement that fails every overrun, none, or reruns the test;
    the listing is matched on the repository-relative path and the function
    name, never on the parameter id."""

    path = tmp_path / "test_sleep.py"
    listing = tmp_path / "changed-tests.txt"
    identity = f"{path.resolve().as_posix()}::test_changed"
    listing.write_text(identity + "\n")
    config = _configure(monkeypatch, scale=0.01, enforced=str(listing))

    changed = FakeItem(
        config,
        path,
        name="test_changed[1]",
        originalname="test_changed",
    )
    changed_report = _measure(changed, 100.0)
    assert not changed_report.passed
    assert changed_report.outcome == "failed"
    assert "test_changed[1]: test took" in str(changed_report.longrepr)
    assert "added or changed by this change" in str(changed_report.longrepr)
    assert len(changed.user_properties) == 1
    assert changed.user_properties[0][0] == OVERRUN_PROPERTY

    untouched = FakeItem(config, path, name="test_untouched")
    untouched_report = _measure(untouched, 100.0)
    assert untouched_report.outcome == "passed"
    assert len(untouched.user_properties) == 1
    assert untouched.user_properties[0][0] == OVERRUN_PROPERTY

    terminal = FakeTerminalReporter()
    pytest_budget.pytest_terminal_summary(cast(Any, terminal))
    assert terminal.sections == ["slow tests"]
    assert len(terminal.messages) == 2
    assert any("test_changed[1]: test took" in line for line in terminal.messages)
    assert any("test_untouched: test took" in line for line in terminal.messages)

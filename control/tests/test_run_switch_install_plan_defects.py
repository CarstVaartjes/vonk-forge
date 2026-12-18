"""A defect in the install-plan step ends the load; a transient cause waits."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from vonk_control.run_switch_operations.errors import (
    RunSwitchRetryLater,
    _RunSwitchDefiniteConflict,
)
from vonk_control.run_switch_operations.executor_phases import ExecutorPhasesMixin


def _transient() -> RuntimeError:
    try:
        raise ConnectionError("down")
    except ConnectionError as cause:
        wrapped = RuntimeError("install plan unavailable")
        wrapped.__cause__ = cause
        return wrapped


def _execute(error: Exception) -> None:
    lifecycle = MagicMock()
    lifecycle.preview_install.side_effect = error
    service = ExecutorPhasesMixin()
    service._lifecycle = lifecycle  # type: ignore[attr-defined]
    plan = SimpleNamespace(
        mapping=SimpleNamespace(mapping_id="mapping", action="reuse"),
        recipe_build_id="build",
    )
    progress = SimpleNamespace(phase_results=(), profile_application_id=None)
    phase = SimpleNamespace(kind="prepare", subphase="runtime-plan", index=0)
    service.execute(
        plan,  # type: ignore[arg-type]
        phase,  # type: ignore[arg-type]
        item_index=0,
        actor="a",
        request_key="k",
        progress=progress,  # type: ignore[arg-type]
    )


def test_a_programming_defect_in_the_install_plan_step_ends_the_load() -> None:
    with pytest.raises(_RunSwitchDefiniteConflict):
        _execute(TypeError("defect"))


def test_a_transient_cause_in_the_install_plan_step_still_waits() -> None:
    with pytest.raises(RunSwitchRetryLater):
        _execute(_transient())

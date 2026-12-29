from __future__ import annotations

import pytest
from pydantic import ValidationError

from vonk_agent_protocol.inventory import HostSettings


def test_io_uring_disabled_is_optional_and_bounded() -> None:
    headless = {
        "display_manager_active": False,
        "graphical_default_target": False,
    }
    assert HostSettings.model_validate(headless).io_uring_disabled is None
    for value in (0, 1, 2, 2**31 - 1):
        assert (
            HostSettings.model_validate(
                headless | {"io_uring_disabled": value}
            ).io_uring_disabled
            == value
        )
    for bad in (-1, 2**31, "1", True):
        with pytest.raises(ValidationError):
            HostSettings.model_validate(headless | {"io_uring_disabled": bad})

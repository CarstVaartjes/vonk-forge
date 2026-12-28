"""Every Controller ``UnknownOutcomeError`` subclass declares a closed typed 503 code,
and ``agent_api/`` request handlers never call ``time.sleep`` (#3262).

The retry-later answer carries the error's ``code`` in ``x-vonk-error-code`` so a
client decides on a closed reason instead of parsing free text. A subclass that
inherits or uses the generic fallback would defeat closed-reason routing.
"""

from __future__ import annotations

import ast
import importlib
import pkgutil
from enum import StrEnum
from pathlib import Path

import vonk_agent_protocol
import vonk_control
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.reason_codes.admission import ControllerErrorCode


def _controller_subclasses() -> list[type[UnknownOutcomeError]]:
    for module in pkgutil.walk_packages(
        vonk_control.__path__, vonk_control.__name__ + "."
    ):
        importlib.import_module(module.name)
    found: list[type[UnknownOutcomeError]] = []
    pending = list(UnknownOutcomeError.__subclasses__())
    while pending:
        subclass = pending.pop()
        pending.extend(subclass.__subclasses__())
        if subclass.__module__.startswith("vonk_control."):
            found.append(subclass)
    return found


def _closed_code_values() -> frozenset[str]:
    """All closed ``StrEnum`` values defined in ``vonk_agent_protocol`` or ``vonk_control``."""
    values: set[str] = set()
    for pkg in (vonk_agent_protocol, vonk_control):
        for module_info in pkgutil.walk_packages(pkg.__path__, pkg.__name__ + "."):
            module = importlib.import_module(module_info.name)
            for obj in vars(module).values():
                if (
                    isinstance(obj, type)
                    and issubclass(obj, StrEnum)
                    and obj is not StrEnum
                ):
                    values.update(member.value for member in obj)
    return frozenset(values)


def test_every_unknown_outcome_subclass_declares_a_typed_code() -> None:
    """Catches a subclass missing its own closed, non-generic typed 503 code."""
    allowed = _closed_code_values() - {ControllerErrorCode.UNAVAILABLE.value}
    bad: list[str] = []
    for subclass in _controller_subclasses():
        code = subclass.__dict__.get("code")
        if not isinstance(code, str) or code not in allowed:
            bad.append(f"{subclass.__module__}.{subclass.__qualname__}: code={code!r}")
    assert not bad, (
        "UnknownOutcomeError subclasses must declare a closed non-generic code:\n"
        + "\n".join(bad)
    )


def test_agent_api_handlers_do_not_call_time_sleep() -> None:
    """Agent HTTP request handlers must not sleep in-request; agents retry instead."""
    agent_api_dir = Path(vonk_control.__file__).resolve().parent / "agent_api"
    offenders: list[str] = []
    for path in sorted(agent_api_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(
            f"{path.name}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "sleep"
        )
    assert offenders == [], (
        f"agent_api request handlers must not call sleep(): {offenders}"
    )


def test_wait_reason_propagation_preserves_domain_subclass_codes() -> None:
    """Passing a default WaitReason to super().__init__ must not clobber domain codes."""
    from vonk_agent_protocol.lifecycle_vocabulary import WaitReason  # noqa: PLC0415
    from vonk_agent_protocol.reason_codes.admission import (  # noqa: PLC0415
        InstallAdmissionCode,
    )
    from vonk_agent_protocol.reason_codes.profiles import (  # noqa: PLC0415
        ProfileReasonCode,
    )
    from vonk_agent_protocol.reason_codes.runtime import (  # noqa: PLC0415
        RuntimePreflightCode,
    )
    from vonk_control.fleet_profiles.contracts import (  # noqa: PLC0415
        FleetProfileAdmissionEffectBusy,
    )
    from vonk_control.install_admission.contracts import (  # noqa: PLC0415
        InstallAdmissionBusy,
        InstallPreflightExpired,
    )

    preflight = InstallPreflightExpired(RuntimePreflightCode.HOST_CHANGED, "host moved")
    assert preflight.code == RuntimePreflightCode.HOST_CHANGED
    assert InstallAdmissionBusy("busy").code == InstallAdmissionCode.CAPACITY_BUSY
    assert (
        FleetProfileAdmissionEffectBusy("busy").code
        == ProfileReasonCode.ADMISSION_EFFECT_BUSY
    )
    direct = UnknownOutcomeError(
        "unreadable", reason=WaitReason.OBSERVATION_UNAVAILABLE
    )
    assert direct.code == WaitReason.OBSERVATION_UNAVAILABLE.value

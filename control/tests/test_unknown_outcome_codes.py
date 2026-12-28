"""Every Controller ``UnknownOutcomeError`` subclass declares its typed 503 code.

The retry-later answer carries the error's ``code`` in ``x-vonk-error-code`` so a
client decides on a closed reason instead of parsing free text. A subclass that
inherits or omits its code would silently fall back to the generic code.
"""

from __future__ import annotations

import importlib
import pkgutil

import vonk_control
from vonk_agent_protocol.outcome import UnknownOutcomeError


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


def test_every_unknown_outcome_subclass_declares_a_typed_code() -> None:
    """Catches a new subclass that would answer an untyped retry-later 503."""
    missing = [
        f"{subclass.__module__}.{subclass.__qualname__}"
        for subclass in _controller_subclasses()
        if not (
            isinstance(subclass.__dict__.get("code"), str) and subclass.__dict__["code"]
        )
    ]
    assert not missing, (
        "UnknownOutcomeError subclasses missing own code:\n" + "\n".join(missing)
    )

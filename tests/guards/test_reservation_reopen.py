"""Only admission makes an existing reservation live again.

Kept because no behaviour test sees a new writer: setting a stored claim back
to active or promised hands its bytes back without re-checking the Spark, and
other work may hold them by then (#3227, an install retry that did this was
deleted). A new claim is a fresh row; a released one returns only under its
node's admission key with the capacity re-checked.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"
# Run admission hands a profile's promise to its run and re-plans its fit under
# the node keys; a failed profile load's restore re-checks the Spark under them.
# The accepted-promise repair is fit-checked by its run caller (``plan_run``),
# but its build caller reopens a memory promise without checking the increment:
# a known follow-up, not an example to copy.
LIVE_STATE_OWNERS = {
    "runs/admission.py",
    "fleet_profiles/claim_restore.py",
    "fleet_profiles/capacity_repair.py",
}
_LIVE = {"ACTIVE", "PROMISED"}


def live_state_writes(source: str) -> list[int]:
    """Lines that assign a live ``ReservationState`` to a row's ``state``."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Assign) or not any(
            isinstance(target, ast.Attribute) and target.attr == "state"
            for target in node.targets
        ):
            continue
        if any(
            isinstance(value, ast.Attribute)
            and value.attr in _LIVE
            and isinstance(value.value, ast.Name)
            and value.value.id == "ReservationState"
            for value in ast.walk(node.value)
        ):
            found.append(node.lineno)
    return found


def test_only_admission_makes_a_stored_reservation_live() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        if str(path.relative_to(SRC)) not in LIVE_STATE_OWNERS
        for line in live_state_writes(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_a_reopened_claim_is_found() -> None:
    source = (
        "def f(claim, other):\n"
        "    claim.state = ReservationState.ACTIVE\n"
        "    other.state = ReservationState.RELEASED\n"
        "    claim.state = ReservationState.ACTIVE if x else ReservationState.PROMISED\n"
    )
    assert live_state_writes(source) == [2, 4]

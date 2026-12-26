"""Only ``runs/route_transitions.py`` writes a run's route state and its hold.

Kept because no behaviour test sees a new writer: a route withdrawn without its
hold, or published with an old one, looks right until the rule that should bring
the run on never fires (#3228).
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"
OWNER = "runs/route_transitions.py"
OWNED = {"route_state", "route_hold"}


def route_writes(source: str) -> list[int]:
    """Lines that assign to a ``route_state`` or ``route_hold`` attribute."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute)
        and node.attr in OWNED
        and isinstance(node.ctx, ast.Store)
    )


def test_only_the_route_transitions_write_a_route() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        if path.relative_to(SRC).as_posix() != OWNER
        for line in route_writes(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_a_direct_route_write_is_found() -> None:
    source = (
        "def f(run, row):\n"
        "    run.route_state = RouteState.WITHDRAWN\n"
        "    run.updated_at, row.route_hold = now, None\n"
        "    return run.route_state == RouteState.PUBLISHED\n"
    )
    assert route_writes(source) == [2, 3]

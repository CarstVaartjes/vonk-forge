"""Run-state sets have one owner: ``runs/states.py``.

Kept because a hand-copied collection of run states or raw run-state words in
another module drifts when the vocabulary or a predicate changes, and no
behaviour test sees a second copy.
"""

from __future__ import annotations

import ast
from pathlib import Path

from vonk_agent_protocol.state_machines import RunState

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"
OWNER = "runs/states.py"
_RUN_STATE_WORDS = frozenset(state.value for state in RunState)
_RUN_STATE_MEMBERS = frozenset(state.name for state in RunState)


def _collection_elements(node: ast.AST) -> list[ast.expr]:
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        return list(node.elts)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if (
            node.func.id in {"frozenset", "set", "tuple", "list"}
            and len(node.args) == 1
        ):
            return _collection_elements(node.args[0])
        if node.func.id == "Literal":
            return list(node.args)
    return []


def run_state_set_lines(source: str) -> list[int]:
    """1-based lines of literal collections carrying 2+ run states."""

    found: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        elements = _collection_elements(node)
        if not elements:
            continue
        enum_members = sum(
            1
            for element in elements
            if isinstance(element, ast.Attribute)
            and isinstance(element.value, ast.Name)
            and element.value.id == "RunState"
            and element.attr in _RUN_STATE_MEMBERS
        )
        strings = [
            element.value
            for element in elements
            if isinstance(element, ast.Constant) and isinstance(element.value, str)
        ]
        raw_words = (
            sum(word in _RUN_STATE_WORDS for word in strings)
            if strings and all(word in _RUN_STATE_WORDS for word in strings)
            else 0
        )
        line = getattr(node, "lineno", None)
        if (enum_members >= 2 or raw_words >= 2) and isinstance(line, int):
            found.add(line)
    return sorted(found)


def test_only_runs_states_lists_run_states() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        if path.relative_to(SRC).as_posix() != OWNER
        for line in run_state_set_lines(path.read_text(encoding="utf-8"))
    ]
    assert found == [], (
        "Import run-state sets and predicates from vonk_control.runs.states "
        "instead of listing RunState values by hand"
    )


def test_run_state_set_guard_catches_sets_literals_and_raw_words() -> None:
    source = (
        "_STATES = {RunState.STARTING, RunState.RUNNING}\n"
        "_ORDER = (RunState.PLANNED, RunState.RUNNING, RunState.FAILED)\n"
        "_LITERAL = Literal[RunState.STOPPING, RunState.STOPPED]\n"
        '_RAW = {"running", "failed"}\n'
        "_ONE = {RunState.RUNNING}\n"
        '_MIXED = {"planned", "building"}\n'
        "x = RunState.RUNNING\n"
    )
    assert run_state_set_lines(source) == [1, 2, 3, 4]

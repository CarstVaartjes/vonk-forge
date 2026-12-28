"""The CLI compares lifecycle and run state words from ``cli_states_generated``.

Kept because a hand-written literal like ``_TERMINAL_STATES = {"succeeded", ...}``
or ``run_state != "running"`` can drift from the Controller vocabulary, include
words the Controller never emits, or miss new ones (#3271).
"""

from __future__ import annotations

import ast
from pathlib import Path

from cluster_profiles.cli_states_generated import (
    LIVE_LIFECYCLE_STATES,
    RUN_LOST,
    RUN_RUNNING,
    TERMINAL_LIFECYCLE_STATES,
)

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "src/cluster_profiles"
_STATE_WORDS = (
    TERMINAL_LIFECYCLE_STATES
    | LIVE_LIFECYCLE_STATES
    | {
        RUN_RUNNING,
        RUN_LOST,
    }
)


def _collection_strings(node: ast.AST) -> list[str]:
    """String literals directly inside a set/list/tuple or set/frozenset call."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id in {"set", "frozenset"} and len(node.args) == 1:
            return _collection_strings(node.args[0])
        return []
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        return [
            elt.value
            for elt in node.elts
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
        ]
    return []


def _operand_state_words(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value] if node.value in _STATE_WORDS else []
    return [word for word in _collection_strings(node) if word in _STATE_WORDS]


def state_word_literals(source: str) -> list[tuple[int, str]]:
    """``(line, word)`` for raw state-word comparisons and hand-written state sets."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Compare):
            if any(
                isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn))
                for op in node.ops
            ):
                for operand in (node.left, *node.comparators):
                    found.extend(
                        (node.lineno, word) for word in _operand_state_words(operand)
                    )
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            words = [
                word for word in _collection_strings(node.value) if word in _STATE_WORDS
            ]
            if len(words) >= 2:
                found.extend((node.lineno, word) for word in words)
    return sorted(set(found))


def test_cli_uses_generated_state_words_for_comparisons() -> None:
    offenders = [
        f"{path.relative_to(CLI)}:{line}: {word!r}"
        for path in sorted(CLI.rglob("*.py"))
        if path.name != "cli_states_generated.py"
        and "generated_control" not in path.relative_to(CLI).parts
        for line, word in state_word_literals(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_raw_state_word_comparisons_and_sets_are_caught() -> None:
    source = (
        '_TERMINAL = {"succeeded", "failed"}\n'
        'if state == "succeeded":\n'
        "    pass\n"
        'if run_state != "running":\n'
        "    pass\n"
        'if state in ("cancelled", "superseded"):\n'
        "    pass\n"
        "if state in TERMINAL_LIFECYCLE_STATES:\n"
        "    pass\n"
        "if run_state != RUN_RUNNING:\n"
        "    pass\n"
        'submit(desired_state="running")\n'
    )
    assert state_word_literals(source) == [
        (1, "failed"),
        (1, "succeeded"),
        (2, "succeeded"),
        (4, "running"),
        (6, "cancelled"),
        (6, "superseded"),
    ]

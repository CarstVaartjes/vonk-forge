"""Cursor selection must use index-friendly ranges, not ``ORDER BY CASE``.

A case ordering across the cursor prevents the database from using the primary
key index for both the range and the order, so a pass can sort the whole due
set before taking one row.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control/waits"


def _mentions_case(expression: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "case"
        for node in ast.walk(expression)
    )


def _has_case_order_by(expression: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "order_by"
        and any(_mentions_case(argument) for argument in node.args)
        for node in ast.walk(expression)
    )


def case_ordered_limits(source: str) -> list[int]:
    """Lines selecting with ``order_by(case(...))`` and ``limit(...)``."""

    tree = ast.parse(source)
    tainted = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and node.value is not None
        and _has_case_order_by(node.value)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    }
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "limit"
        ):
            continue
        receiver = node.func.value
        names = {
            inner.id for inner in ast.walk(receiver) if isinstance(inner, ast.Name)
        }
        if _has_case_order_by(receiver) or names & tainted:
            lines.add(node.lineno)
    return sorted(lines)


def test_due_wait_selection_never_orders_by_case_with_limit() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        for line in case_ordered_limits(path.read_text(encoding="utf-8"))
    ]
    assert found == [], (
        "Select the next due wait with range predicates on the key instead of "
        "order_by(case(...)).limit(...)"
    )


def test_case_ordered_limit_is_found() -> None:
    source = (
        "def f(session, statement, keys, cursor):\n"
        "    statement = statement.order_by(\n"
        "        case((tuple_(*keys) > tuple_(*cursor), 0), else_=1)\n"
        "    )\n"
        "    return session.execute(\n"
        "        statement.order_by(*keys).limit(1)\n"
        "    ).one_or_none()\n"
    )
    assert case_ordered_limits(source) == [6]


def test_plain_order_by_limit_and_case_without_limit_are_allowed() -> None:
    source = (
        "def f(session, statement, keys):\n"
        "    ordered = session.execute(statement.order_by(*keys).limit(1))\n"
        "    labelled = select(case((keys[0] > 1, 0), else_=1))\n"
        "    return ordered, labelled\n"
    )
    assert case_ordered_limits(source) == []

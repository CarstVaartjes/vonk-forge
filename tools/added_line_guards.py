#!/usr/bin/env python3
"""Refuse a diff that newly adds ``exclude_none=True`` or a defect-to-wait handler.

A document dumped without its ``None`` values and later validated back through
a contract with a nullable-but-required field fails with "Field required".
Store and re-read dumps keep their nulls. An output-only dump (an API view, a
hash input, a third party's document) carries ``# output-only`` on the same
line, stating that nothing reads it back. Only added lines are checked, so the
pre-existing sites are untouched.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.patch_lines import (  # noqa: E402 -- the repository imports follow the repository root's sys.path entry
    added_lines,
)

SCOPE = "control/src/"
FORBIDDEN = "exclude_none=True"
MARKER = "# output-only"


def violations(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each added line that drops nulls without the marker."""
    found = []
    for path, numbers in added_lines(patch).items():
        file = root / path
        if not path.startswith(SCOPE) or not numbers or not file.is_file():
            continue
        lines = file.read_text(encoding="utf-8").splitlines()
        for number in sorted(numbers):
            text = lines[number - 1]
            if FORBIDDEN in text and MARKER not in text:
                found.append(f"{path}:{number}")
    return found


DEFECTS = {"TypeError", "KeyError", "Exception", "BaseException"}
CLASSIFIER_CALL = "retry_later_unless_deterministic"
DEFINITE = "is_definite"


def _names(node: ast.AST) -> set[str]:
    return {
        part.id if isinstance(part, ast.Name) else part.attr
        for part in ast.walk(node)
        if isinstance(part, (ast.Name, ast.Attribute))
    }


def _calls(node: ast.AST, name: str) -> bool:
    return any(
        isinstance(part, ast.Call)
        and isinstance(part.func, (ast.Name, ast.Attribute))
        and (part.func.id if isinstance(part.func, ast.Name) else part.func.attr)
        == name
        for part in ast.walk(node)
    )


def _tests_definite(test: ast.expr) -> bool:
    """``is_definite(...)``, alone or as one operand of an ``and``/``or``."""
    operands = test.values if isinstance(test, ast.BoolOp) else [test]
    return any(
        isinstance(item, ast.Call) and _calls(item, DEFINITE) for item in operands
    )


def _classifies(handler: ast.ExceptHandler) -> bool:
    """A ``retry_later_unless_deterministic(...)`` call, or an ``if`` on
    ``is_definite(...)`` that re-raises or ends the operation (raises or returns);
    a bare mention is not enough."""
    return any(
        _calls(stmt, CLASSIFIER_CALL)
        or any(
            isinstance(node, ast.If)
            and _tests_definite(node.test)
            and any(
                isinstance(item, (ast.Raise, ast.Return))
                for stmt_in_if in node.body
                for item in ast.walk(stmt_in_if)
            )
            for node in ast.walk(stmt)
        )
        for stmt in handler.body
    )


def _is_wait(node: ast.AST) -> bool:
    if isinstance(node, (ast.Pass, ast.Continue)):
        return True
    if isinstance(node, ast.Return):
        return node.value is None or ast.unparse(node.value) == "None"
    if isinstance(node, ast.Assign):
        return ast.unparse(node.value) == "None"
    return False


def _turns_defect_into_wait(handler: ast.ExceptHandler) -> bool:
    caught = _names(handler.type) if handler.type is not None else DEFECTS
    if not caught & DEFECTS or _classifies(handler):
        return False
    names = {name.lower() for stmt in handler.body for name in _names(stmt)}
    return any("unavailable" in name or "retrylater" in name for name in names) or any(
        _is_wait(node) for stmt in handler.body for node in ast.walk(stmt)
    )


def defect_waits(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each ``except`` with an added line that catches a
    TypeError or KeyError (also bare, ``Exception``, ``BaseException``) and turns
    it into a wait (a retry-later or ``*unavailable`` call or blocker, ``return
    None``, ``x = None``, ``pass``, ``continue``) without classifying the cause."""
    found: list[tuple[str, int]] = []
    for path, numbers in added_lines(patch).items():
        file = root / path
        if not path.startswith(SCOPE) or not numbers or not file.is_file():
            continue
        text = file.read_text(encoding="utf-8")
        found.extend(
            (path, node.lineno)
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.ExceptHandler)
            and any(
                node.lineno <= number <= (node.end_lineno or node.lineno)
                for number in numbers
            )
            and _turns_defect_into_wait(node)
        )
    return [f"{path}:{number}" for path, number in sorted(found)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("patch", help="unified diff file")
    patch = Path(parser.parse_args().patch).read_text(encoding="utf-8")
    waits = defect_waits(patch)
    for site in waits:
        print(
            f"{site}: a TypeError/KeyError is a defect, not a wait; classify it with"
            f" retry_later_unless_deterministic or is_definite",
            file=sys.stderr,
        )
    found = violations(patch)
    for site in found:
        print(
            f"{site}: exclude_none=True drops the nulls a contract may require;"
            f" keep them, or mark an output-only dump with '{MARKER}'",
            file=sys.stderr,
        )
    return 1 if found or waits else 0


if __name__ == "__main__":
    raise SystemExit(main())

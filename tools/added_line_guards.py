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


DEFECTS = {"TypeError", "KeyError"}
CLASSIFIERS = {"retry_later_unless_deterministic", "is_definite"}
WAIT_MARKER = "# transient-ok"


def _names(node: ast.AST) -> set[str]:
    return {
        part.id if isinstance(part, ast.Name) else part.attr
        for part in ast.walk(node)
        if isinstance(part, (ast.Name, ast.Attribute))
    }


def _turns_defect_into_wait(handler: ast.ExceptHandler) -> bool:
    caught = _names(handler.type) if handler.type is not None else set()
    if not caught & DEFECTS:
        return False
    names = {name for stmt in handler.body for name in _names(stmt)}
    if names & CLASSIFIERS:
        return False
    waits = "RunSwitchRetryLater" in names or any(
        name.endswith("_UNAVAILABLE") for name in names
    )
    returns_none = any(
        isinstance(node, ast.Return)
        and (node.value is None or ast.unparse(node.value) == "None")
        for stmt in handler.body
        for node in ast.walk(stmt)
    )
    return waits or returns_none


def defect_waits(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each added ``except`` that catches a TypeError or KeyError
    and turns it into a wait (a ``RunSwitchRetryLater``, an ``*_UNAVAILABLE``
    blocker or ``return None``) without classifying the cause first."""
    found: list[tuple[str, int]] = []
    for path, numbers in added_lines(patch).items():
        file = root / path
        if not path.startswith(SCOPE) or not numbers or not file.is_file():
            continue
        text = file.read_text(encoding="utf-8")
        lines = text.splitlines()
        found.extend(
            (path, node.lineno)
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.ExceptHandler)
            and node.lineno in numbers
            and WAIT_MARKER not in lines[node.lineno - 1]
            and _turns_defect_into_wait(node)
        )
    return [f"{path}:{number}" for path, number in sorted(found)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("patch", help="unified diff file")
    patch = Path(parser.parse_args().patch).read_text(encoding="utf-8")
    for site in defect_waits(patch):
        print(
            f"{site}: a TypeError/KeyError is a defect, not a wait; classify it with"
            f" retry_later_unless_deterministic or is_definite, or mark '{WAIT_MARKER}'",
            file=sys.stderr,
        )
    found = violations(patch)
    for site in found:
        print(
            f"{site}: exclude_none=True drops the nulls a contract may require;"
            f" keep them, or mark an output-only dump with '{MARKER}'",
            file=sys.stderr,
        )
    return 1 if found or defect_waits(patch) else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Guard: STORAGE_WAIT_CODES has one owner in vonk_control.storage_demands."""

from __future__ import annotations

import ast
from pathlib import Path

_CONTROL_ROOT = Path(__file__).resolve().parents[2] / "control" / "src" / "vonk_control"
_OWNER = _CONTROL_ROOT / "storage_demands.py"
_WAIT_CODE_ATTRS = frozenset(
    {"INSUFFICIENT_DISK", "DISK_EVICTION_PLANNED", "INSUFFICIENT_AFTER_EVICTION"}
)


def _collection_wait_attrs(node: ast.AST) -> set[str]:
    elements: list[ast.expr] | None = None
    if isinstance(node, (ast.Set, ast.Tuple, ast.List)):
        elements = list(node.elts)
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"frozenset", "set"}
        and len(node.args) == 1
        and isinstance(node.args[0], (ast.Set, ast.Tuple, ast.List))
    ):
        elements = list(node.args[0].elts)
    if elements is None:
        return set()
    attrs: set[str] = set()
    for elt in elements:
        if isinstance(elt, ast.Attribute) and elt.attr in _WAIT_CODE_ATTRS:
            attrs.add(elt.attr)
    return attrs


def test_storage_wait_codes_has_one_owner() -> None:
    """No production module outside storage_demands.py may hand-copy the storage wait code set."""
    offenders: list[str] = []
    for path in sorted(_CONTROL_ROOT.rglob("*.py")):
        if path == _OWNER:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            attrs = _collection_wait_attrs(node)
            if len(attrs) >= 2:
                rel = path.relative_to(_CONTROL_ROOT)
                offenders.append(
                    f"{rel}:{getattr(node, 'lineno', 0)} ({sorted(attrs)})"
                )
    assert offenders == [], (
        "Duplicate storage wait code set outside vonk_control.storage_demands: "
        + ", ".join(offenders)
    )

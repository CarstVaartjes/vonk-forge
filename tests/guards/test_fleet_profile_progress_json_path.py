"""Profile application filters use the indexed sub-state columns, not progress JSON paths."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"

_COLUMN_NAMES = {"FleetProfileApplication"}
_TABLE_NAMES = {"fleet_profile_applications"}
_SQL_JSON_PATH = re.compile(
    r"fleet_profile_applications[^\n;]*(?:progress\s*(?:->>?|#>>?)|"
    r"json(?:_b)?_extract(?:_path)?\s*\([^)]*progress)",
    re.IGNORECASE | re.DOTALL,
)


def _is_profile_progress(expression: ast.AST, aliases: set[str]) -> bool:
    if isinstance(expression, ast.Name) and expression.id in aliases:
        return True
    if not isinstance(expression, ast.Attribute) or expression.attr != "progress":
        return False
    base = expression.value
    if isinstance(base, ast.Name) and base.id in _COLUMN_NAMES:
        return True
    # fleet_profile_applications.c.progress
    return (
        isinstance(base, ast.Attribute)
        and base.attr == "c"
        and isinstance(base.value, ast.Name)
        and base.value.id in _TABLE_NAMES
    )


def progress_json_path_filters(source: str) -> list[int]:
    """Line numbers of SQL JSON-path filters on FleetProfileApplication.progress."""

    tree = ast.parse(source)
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_profile_progress(node.value, aliases):
            aliases.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and _is_profile_progress(
            node.value, aliases
        ):
            lines.add(node.lineno)
        elif isinstance(node, ast.Call):
            function = node.func
            name = (
                function.attr
                if isinstance(function, ast.Attribute)
                else function.id
                if isinstance(function, ast.Name)
                else ""
            )
            if name in {
                "json_extract",
                "jsonb_extract_path",
                "json_extract_path",
                "jsonb_extract_path_text",
                "json_extract_path_text",
            } and any(
                _is_profile_progress(argument, aliases) for argument in node.args
            ):
                lines.add(node.lineno)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _SQL_JSON_PATH.search(node.value)
        ):
            lines.add(node.lineno)
    return sorted(lines)


def test_no_json_path_filter_reads_profile_application_progress() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        for line in progress_json_path_filters(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_json_path_filter_is_found() -> None:
    source = (
        "def f(row):\n"
        "    query = select(FleetProfileApplication).where(\n"
        "        FleetProfileApplication.progress['cancellation']['state'].as_string()\n"
        "        == 'observing'\n"
        "    )\n"
        "    progress = FleetProfileApplication.progress\n"
        "    other = select(FleetProfileApplication).where(\n"
        "        progress['admission_pending'].as_boolean().is_(True)\n"
        "    )\n"
        "    raw = text(\"SELECT * FROM fleet_profile_applications WHERE progress ->> 'admission_pending' = 'true'\")\n"
        "    in_memory = row.progress['admission_pending']\n"
        "    return query, other, raw, in_memory\n"
    )
    assert progress_json_path_filters(source) == [3, 8, 10]

"""Job result filters use generated columns or typed contracts, not JSON paths."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"

_COLUMN_NAMES = {"Job"}
_TABLE_NAMES = {"jobs"}
_SQL_JSON_PATH = re.compile(
    r"\bjobs\b[^;]*(?:result\s*(?:::\w+\s*)?(?:->>?|#>>?)|"
    r"jsonb?_extract(?:_path)?(?:_text)?\s*\([^)]*result)",
    re.IGNORECASE | re.DOTALL,
)


def _is_job_result(expression: ast.AST, aliases: set[str]) -> bool:
    if isinstance(expression, ast.Name) and expression.id in aliases:
        return True
    if not isinstance(expression, ast.Attribute) or expression.attr != "result":
        return False
    base = expression.value
    if isinstance(base, ast.Name) and base.id in _COLUMN_NAMES:
        return True
    return (
        isinstance(base, ast.Attribute)
        and base.attr == "c"
        and isinstance(base.value, ast.Name)
        and base.value.id in _TABLE_NAMES
    )


def job_result_json_path_filters(source: str) -> list[int]:
    """Line numbers of SQL JSON-path filters on Job.result."""

    tree = ast.parse(source)
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_job_result(node.value, aliases):
            aliases.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and _is_job_result(node.value, aliases):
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
            } and any(_is_job_result(argument, aliases) for argument in node.args):
                lines.add(node.lineno)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _SQL_JSON_PATH.search(node.value)
        ):
            lines.add(node.lineno)
    return sorted(lines)


def test_no_json_path_filter_reads_job_result() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        for line in job_result_json_path_filters(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_job_result_json_path_filter_is_found() -> None:
    source = (
        "def f(row):\n"
        "    query = select(Job).where(\n"
        "        Job.result['cancel_request_id'].as_string() == 'req-1'\n"
        "    )\n"
        "    res = Job.result\n"
        "    other = select(Job).where(res['recovery'].as_string().is_(None))\n"
        "    raw = text(\"SELECT id FROM jobs WHERE result ->> 'recovery' IS NULL\")\n"
        "    in_memory = row.result['recovery']\n"
        "    return query, other, raw, in_memory\n"
    )
    assert job_result_json_path_filters(source) == [3, 6, 7]

"""AgentOperation payload filters use generated columns, not JSON paths."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"

_COLUMN_NAMES = {"AgentOperation", "StoredOperation"}
_TABLE_NAMES = {"agent_operations"}
_SQL_JSON_PATH = re.compile(
    r"\bagent_operations\b[^;]*(?:payload\s*(?:::\w+\s*)?(?:->>?|#>>?)|"
    r"jsonb?_extract(?:_path)?(?:_text)?\s*\([^)]*payload)",
    re.IGNORECASE | re.DOTALL,
)


def _is_operation_payload(expression: ast.AST, aliases: set[str]) -> bool:
    if isinstance(expression, ast.Name) and expression.id in aliases:
        return True
    if not isinstance(expression, ast.Attribute) or expression.attr != "payload":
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


def agent_operation_payload_json_path_filters(source: str) -> list[int]:
    """Line numbers of SQL JSON-path filters on AgentOperation.payload."""

    tree = ast.parse(source)
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_operation_payload(node.value, aliases):
            aliases.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and _is_operation_payload(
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
                _is_operation_payload(argument, aliases) for argument in node.args
            ):
                lines.add(node.lineno)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _SQL_JSON_PATH.search(node.value)
        ):
            lines.add(node.lineno)
    return sorted(lines)


def test_no_json_path_filter_reads_agent_operation_payload() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        for line in agent_operation_payload_json_path_filters(
            path.read_text(encoding="utf-8")
        )
    ]
    assert found == []


def test_agent_operation_payload_json_path_filter_is_found() -> None:
    source = (
        "def f(row):\n"
        "    query = select(AgentOperation).where(\n"
        "        AgentOperation.payload['run_id'].as_string() == 'r1'\n"
        "    )\n"
        "    stored = select(StoredOperation).where(\n"
        "        StoredOperation.payload['build_id'].as_string() == 'b1'\n"
        "    )\n"
        "    alias = AgentOperation.payload\n"
        "    other = select(AgentOperation).where(alias['installation_id'].as_string() == 'i1')\n"
        "    raw = text(\"SELECT id FROM agent_operations WHERE payload ->> 'run_id' = 'r1'\")\n"
        "    in_memory = row.payload['run_id']\n"
        "    return query, stored, other, raw, in_memory\n"
    )
    assert agent_operation_payload_json_path_filters(source) == [3, 6, 9, 10]

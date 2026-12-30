"""Job filters use indexed columns, never SQL JSON paths on ``jobs.payload``."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"

_SQL_JSON_PATH = re.compile(
    r"\bjobs\b[^;]*(?:\bpayload\s*(?:::\w+\s*)?(?:->>?|#>>?)|"
    r"jsonb?_extract(?:_path)?(?:_text)?\s*\([^)]*\bpayload\b)",
    re.IGNORECASE | re.DOTALL,
)


def _is_job_payload(expression: ast.AST, aliases: set[str]) -> bool:
    if isinstance(expression, ast.Name) and expression.id in aliases:
        return True
    if not isinstance(expression, ast.Attribute) or expression.attr != "payload":
        return False
    base = expression.value
    if isinstance(base, ast.Name) and base.id == "Job":
        return True
    # jobs.c.payload
    return (
        isinstance(base, ast.Attribute)
        and base.attr == "c"
        and isinstance(base.value, ast.Name)
        and base.value.id == "jobs"
    )


def job_payload_json_path_filters(source: str) -> list[int]:
    """Line numbers of SQL JSON-path filters on ``Job.payload``."""

    tree = ast.parse(source)
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_job_payload(node.value, aliases):
            aliases.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and _is_job_payload(node.value, aliases):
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
            } and any(_is_job_payload(argument, aliases) for argument in node.args):
                lines.add(node.lineno)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _SQL_JSON_PATH.search(node.value)
        ):
            lines.add(node.lineno)
    return sorted(lines)


def test_no_json_path_filter_reads_job_payload() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        for line in job_payload_json_path_filters(path.read_text(encoding="utf-8"))
    ]
    assert found == []


def test_json_path_filter_is_found() -> None:
    source = (
        "def f(job):\n"
        "    query = select(Job).where(\n"
        "        Job.payload['plan_digest'].as_string() == 'abc'\n"
        "    )\n"
        "    node = Job.payload\n"
        "    other = select(Job).where(\n"
        "        node['workload_intent_ordinal'].as_integer().is_(None)\n"
        "    )\n"
        "    raw = text(\"SELECT id FROM jobs WHERE payload ->> 'plan_digest' = 'abc'\")\n"
        "    multiline = text(\n"
        "        'SELECT id FROM jobs\\n'\n"
        "        \"WHERE payload::jsonb ->> 'plan_digest' = 'abc'\"\n"
        "    )\n"
        "    extracted = text(\n"
        "        \"SELECT id FROM jobs WHERE jsonb_extract_path_text(payload, 'plan', 'build_id') = 'b'\"\n"
        "    )\n"
        "    in_memory = job.payload['plan_digest']\n"
        "    return query, other, raw, multiline, extracted, in_memory\n"
    )
    assert job_payload_json_path_filters(source) == [3, 7, 9, 11, 15]

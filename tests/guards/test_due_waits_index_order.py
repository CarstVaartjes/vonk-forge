"""Added-line guard tests for ``order_by(case(...)).limit(...)`` across ``control/src/``."""

from __future__ import annotations

from pathlib import Path

from tools.added_line_guards import case_order_limits


def _patch(rel_path: str, added_lines_text: list[str], start_line: int = 1) -> str:
    body = "\n".join(f"+{line}" for line in added_lines_text)
    return (
        f"--- a/{rel_path}\n"
        f"+++ b/{rel_path}\n"
        f"@@ -0,0 +{start_line},{len(added_lines_text)} @@\n"
        f"{body}\n"
    )


def test_added_line_guard_catches_order_by_case_limit_anywhere_in_control_src(
    tmp_path: Path,
) -> None:
    rel = "control/src/vonk_control/jobs/example.py"
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    lines = [
        "def pick(statement, key, cursor):",
        "    return statement.order_by(case((key > cursor, 0), else_=1)).limit(1)",
    ]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert case_order_limits(_patch(rel, lines), root=tmp_path) == [f"{rel}:2"]


def test_added_line_guard_catches_split_statement_order_by_case_limit(
    tmp_path: Path,
) -> None:
    rel = "control/src/vonk_control/waits/split_example.py"
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    lines = [
        "def pick(statement, keys, cursor):",
        "    if cursor is not None:",
        "        statement = statement.order_by(case((tuple_(*keys) > tuple_(*cursor), 0), else_=1))",
        "    statement = statement.order_by(*keys).limit(1)",
        "    return statement",
    ]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert case_order_limits(_patch(rel, lines), root=tmp_path) == [f"{rel}:3"]


def test_added_line_guard_allows_index_range_queries(tmp_path: Path) -> None:
    rel = "control/src/vonk_control/waits/example.py"
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    lines = [
        "def pick(statement, key, cursor):",
        "    return statement.where(key > cursor).order_by(key).limit(1)",
    ]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert case_order_limits(_patch(rel, lines), root=tmp_path) == []

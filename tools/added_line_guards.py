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
import re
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


WAIT_SCOPE = "control/src/vonk_control/run_switch_operations/"
DEFECTS = {"TypeError", "KeyError", "Exception", "BaseException"}
CLASSIFIER_CALL = "retry_later_unless_deterministic"
DEFINITE = "is_definite"


def _names(node: ast.AST) -> set[str]:
    return {
        part.id if isinstance(part, ast.Name) else part.attr
        for part in ast.walk(node)
        if isinstance(part, (ast.Name, ast.Attribute))
    }


def _has_wait(statements: list[ast.stmt]) -> bool:
    """A call or name that says retry-later or unavailable."""
    return any(
        "unavailable" in name.lower() or "retrylater" in name.lower()
        for stmt in statements
        for name in _names(stmt)
    )


def _called(call: ast.AST | None, name: str) -> ast.Call | None:
    if (
        isinstance(call, ast.Call)
        and isinstance(call.func, (ast.Name, ast.Attribute))
        and (call.func.id if isinstance(call.func, ast.Name) else call.func.attr)
        == name
    ):
        return call
    return None


def _is_classified_raise(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Raise) and _called(stmt.exc, CLASSIFIER_CALL) is not None
    )


def _is_definite_guard(stmt: ast.stmt, caught: str | None) -> bool:
    """``if is_definite(<caught>) [and ...]:`` whose body raises and waits not."""
    if not isinstance(stmt, ast.If) or caught is None:
        return False
    operands = stmt.test.values if isinstance(stmt.test, ast.BoolOp) else [stmt.test]
    if isinstance(stmt.test, ast.BoolOp) and not isinstance(stmt.test.op, ast.And):
        return False
    return (
        any(
            (call := _called(item, DEFINITE)) is not None
            and len(call.args) == 1
            and isinstance(call.args[0], ast.Name)
            and call.args[0].id == caught
            for item in operands
        )
        and any(
            isinstance(node, ast.Raise) for item in stmt.body for node in ast.walk(item)
        )
        and not _has_wait(stmt.body)
    )


def _turns_defect_into_wait(handler: ast.ExceptHandler) -> bool:
    caught = _names(handler.type) if handler.type is not None else DEFECTS
    if not caught & DEFECTS:
        return False
    if any(_is_definite_guard(stmt, handler.name) for stmt in handler.body):
        return False
    return _has_wait([s for s in handler.body if not _is_classified_raise(s)])


def defect_waits(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each added ``except`` under ``run_switch_operations/`` that catches a
    TypeError or KeyError (also bare, ``Exception``, ``BaseException``) and turns
    it into a wait (a call or name containing ``retrylater`` or ``unavailable``)
    without classifying the cause."""
    found: list[tuple[str, int]] = []
    for path, numbers in added_lines(patch).items():
        file = root / path
        if not path.startswith(WAIT_SCOPE) or not numbers or not file.is_file():
            continue
        text = file.read_text(encoding="utf-8")
        found.extend(
            (path, node.lineno)
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.ExceptHandler)
            and node.lineno in numbers
            and _turns_defect_into_wait(node)
        )
    return [f"{path}:{number}" for path, number in sorted(found)]


def _call_chain(node: ast.Call) -> list[ast.Call]:
    chain: list[ast.Call] = []
    current: ast.AST = node
    while isinstance(current, ast.Call):
        chain.append(current)
        if isinstance(current.func, ast.Attribute):
            current = current.func.value
        else:
            break
    return chain


def _is_order_by_case(call: ast.Call) -> bool:
    if not (isinstance(call.func, ast.Attribute) and call.func.attr == "order_by"):
        return False
    return any(
        _called(sub, "case") is not None for arg in call.args for sub in ast.walk(arg)
    )


def _is_limit_call(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Attribute) and call.func.attr == "limit"


def _base_name(node: ast.AST) -> str | None:
    current = node
    while isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute):
        current = current.func.value
    return current.id if isinstance(current, ast.Name) else None


def _span(node: ast.AST) -> set[int]:
    start = getattr(node, "lineno", 0)
    end = getattr(node, "end_lineno", start) or start
    return set(range(start, end + 1)) if start else set()


def case_order_limits(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each added ``order_by(case(...))`` combined with ``.limit(...)`` in ``control/src/``."""
    found: set[tuple[str, int]] = set()
    for path, numbers in added_lines(patch).items():
        file = root / path
        if not path.startswith(SCOPE) or not numbers or not file.is_file():
            continue
        tree = ast.parse(file.read_text(encoding="utf-8"))
        for scope in [
            tree,
            *(
                n
                for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            ),
        ]:
            tainted: dict[str, tuple[int, set[int]]] = {}
            nodes = list(ast.walk(scope))
            # Collect variables assigned an order_by(case(...)) expression (two passes for rebindings).
            for _ in range(2):
                for node in nodes:
                    if (
                        not isinstance(node, (ast.Assign, ast.AnnAssign))
                        or node.value is None
                    ):
                        continue
                    targets = (
                        node.targets if isinstance(node, ast.Assign) else [node.target]
                    )
                    chain = (
                        _call_chain(node.value)
                        if isinstance(node.value, ast.Call)
                        else []
                    )
                    case_calls = [c for c in chain if _is_order_by_case(c)]
                    base = _base_name(node.value)
                    source_info: tuple[int, set[int]] | None = None
                    if case_calls:
                        source_info = (case_calls[0].lineno, _span(node))
                    elif base is not None and base in tainted:
                        line, lines = tainted[base]
                        source_info = (line, lines | _span(node))
                    if source_info is not None:
                        for target in targets:
                            if isinstance(target, ast.Name):
                                tainted[target.id] = source_info
            for node in nodes:
                if not isinstance(node, ast.Call):
                    continue
                chain = _call_chain(node)
                if not any(_is_limit_call(c) for c in chain):
                    continue
                case_calls = [c for c in chain if _is_order_by_case(c)]
                if case_calls:
                    touched = {line for c in chain for line in _span(c)}
                    if touched & numbers:
                        found.add((path, case_calls[0].lineno))
                    continue
                base = _base_name(node)
                if base is not None and base in tainted:
                    case_line, taint_lines = tainted[base]
                    touched = taint_lines | {line for c in chain for line in _span(c)}
                    if touched & numbers:
                        found.add((path, case_line))
    return [f"{path}:{number}" for path, number in sorted(found)]


DIGEST_SCOPE = (
    "agent_protocol/src/",
    "control/src/",
    "src/",
    "nas_setup/src/",
    "qualification/src/",
    "rust/crates/",
)
DIGEST_OWNERS = {
    "agent_protocol/src/vonk_agent_protocol/identifiers.py",
    "rust/crates/vonk-agent-protocol/src/canonical.rs",
    "rust/crates/vonk-agent-protocol/src/generated.rs",
    "rust/crates/vonk-wire-codegen/src/bounds.rs",
}
_DIGEST_LITERAL = re.compile(r"\[[^\]]*(?:0-9|a-f|A-F)[^\]]*\]\{64\}")
_RUST_HEX_CHECK = re.compile(r"is_ascii_hexdigit|b'a'\.\.=b'f'")
_RUST_DIGEST_LEN = re.compile(r"\.len\(\)\s*(?:==|!=)\s*(?:64|71)\b")


def _test_source(path: str) -> bool:
    name = Path(path).name
    return (
        "/tests/" in f"/{path}"
        or name.startswith("test_")
        or name.endswith("_tests.rs")
        or name in {"tests.rs", "test_support.rs"}
    )


def _inline_rust_digest_check(lines: list[str], number: int) -> bool:
    line = lines[number - 1]
    if not _RUST_HEX_CHECK.search(line):
        return False
    start = max(0, number - 7)
    end = min(len(lines), number + 3)
    return any(_RUST_DIGEST_LEN.search(lines[i]) for i in range(start, end))


def inline_digest_patterns(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each added inline 64-hex digest regex or Rust hex check."""
    found = []
    for path, numbers in added_lines(patch).items():
        if (
            path in DIGEST_OWNERS
            or not path.startswith(DIGEST_SCOPE)
            or _test_source(path)
            or Path(path).suffix not in {".py", ".rs"}
            or not numbers
        ):
            continue
        file = root / path
        if not file.is_file():
            continue
        lines = file.read_text(encoding="utf-8").splitlines()
        is_rust = Path(path).suffix == ".rs"
        found.extend(
            f"{path}:{number}"
            for number in sorted(numbers)
            if number <= len(lines)
            and (
                _DIGEST_LITERAL.search(lines[number - 1])
                or (is_rust and _inline_rust_digest_check(lines, number))
            )
        )
    return found


_TEST_GIT_SCOPE = ("tests/", "control/tests/")
_TEST_GIT_INVOCATION = re.compile(
    r"""(?:\[\s*["']git["']|\bgit\s+init\b|\bsubprocess\.\w+\([^)]*["']git["'])"""
)


def git_in_tests(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each added line under tests that invokes ``git``."""
    found = []
    for path, numbers in added_lines(patch).items():
        if (
            not path.startswith(_TEST_GIT_SCOPE)
            or path.startswith("tests/guards/test_added_")
            or Path(path).suffix != ".py"
            or not numbers
        ):
            continue
        file = root / path
        if not file.is_file():
            continue
        lines = file.read_text(encoding="utf-8").splitlines()
        found.extend(
            f"{path}:{number}"
            for number in sorted(numbers)
            if number <= len(lines)
            and not lines[number - 1].lstrip().startswith("#")
            and _TEST_GIT_INVOCATION.search(lines[number - 1])
        )
    return found


_CROSS_CLOCK_SCOPE = "control/src/vonk_control/"
_CROSS_CLOCK_COMPARE = re.compile(
    r"""(?:\bobserved_at\b|\bobservation_observed_at\b|\binventory_observed_at\b)"""
    r"""\s*(?:<=|>=|<|>)\s*"""
    r"""[^\n#]*(?:\bupdated_at\b|\bstopped_at\b|\bdeadline\b|\bsince\b)"""
    r"""|(?:\bupdated_at\b|\bstopped_at\b|\bdeadline\b|\bsince\b)"""
    r"""[^\n#]*(?:<=|>=|<|>)\s*"""
    r"""[^\n#]*(?:\bobserved_at\b|\bobservation_observed_at\b|\binventory_observed_at\b)"""
)


def cross_clock_freshness(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each added line comparing agent observed_at to Controller time."""
    found = []
    for path, numbers in added_lines(patch).items():
        if (
            not path.startswith(_CROSS_CLOCK_SCOPE)
            or Path(path).suffix != ".py"
            or not numbers
        ):
            continue
        file = root / path
        if not file.is_file():
            continue
        lines = file.read_text(encoding="utf-8").splitlines()
        found.extend(
            f"{path}:{number}"
            for number in sorted(numbers)
            if number <= len(lines)
            and not lines[number - 1].lstrip().startswith("#")
            and _CROSS_CLOCK_COMPARE.search(lines[number - 1])
        )
    return found


_RAW_JSON_LOADS_SCOPE = "control/src/vonk_control/"
_RAW_JSON_LOADS_OWNERS = frozenset({"control/src/vonk_control/strict_json.py"})


def _is_raw_json_loads_call(
    node: ast.Call, json_modules: set[str], loads_aliases: set[str]
) -> bool:
    func = node.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "loads"
        and isinstance(func.value, ast.Name)
        and func.value.id in json_modules
    ) or (isinstance(func, ast.Name) and func.id in loads_aliases)


def raw_json_loads(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each newly added raw ``json.loads`` call outside ``strict_json.py``."""
    found: list[tuple[str, int]] = []
    for path, numbers in added_lines(patch).items():
        if (
            path in _RAW_JSON_LOADS_OWNERS
            or not path.startswith(_RAW_JSON_LOADS_SCOPE)
            or Path(path).suffix != ".py"
            or not numbers
        ):
            continue
        file = root / path
        if not file.is_file():
            continue
        tree = ast.parse(file.read_text(encoding="utf-8"))
        json_modules: set[str] = set()
        loads_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "json":
                        json_modules.add(alias.asname or "json")
            elif isinstance(node, ast.ImportFrom) and node.module == "json":
                for alias in node.names:
                    if alias.name == "loads":
                        loads_aliases.add(alias.asname or "loads")
        if not json_modules and not loads_aliases:
            continue
        found.extend(
            (path, node.lineno)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and node.lineno in numbers
            and _is_raw_json_loads_call(node, json_modules, loads_aliases)
        )
    return [f"{path}:{number}" for path, number in sorted(found)]


_NEW_LOCK_SCOPE = "control/src/vonk_control/"
_NEW_LOCK_ALLOWED_EXACT = frozenset(
    {
        "control/src/vonk_control/db/startup.py",
        "control/src/vonk_control/exact_integer_adoption.py",
        "control/src/vonk_control/pki/local_ca.py",
    }
)
_NEW_LOCK_ALLOWED_PREFIXES = (
    "control/src/vonk_control/enrollment/",
    "control/src/vonk_control/security/",
)
_NEW_LOCK_FORBIDDEN = re.compile(
    r"\bFOR\s+(?:NO\s+KEY\s+)?UPDATE\b|\bFOR\s+SHARE\b"
    r"|\bLOCK\s+TABLE\b|\bpg_(?:try_)?advisory\w*\b",
    re.IGNORECASE,
)


def _call_skips_locked(call: ast.Call) -> bool:
    for keyword in call.keywords:
        if keyword.arg == "skip_locked":
            return (
                isinstance(keyword.value, ast.Constant) and keyword.value.value is True
            )
        if keyword.arg == "with_for_update" and isinstance(keyword.value, ast.Dict):
            return any(
                isinstance(key, ast.Constant)
                and key.value == "skip_locked"
                and isinstance(value, ast.Constant)
                and value.value is True
                for key, value in zip(
                    keyword.value.keys, keyword.value.values, strict=True
                )
            )
    return False


def new_sql_locks(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each added SQL lock outside approved L12 categories.

    Allowed categories:
    - ``skip_locked`` work claims (checked on the exact AST call node)
    - startup migrations / schema adoption (``db/startup.py``, ``exact_integer_adoption.py``)
    - enrollment and security edges (``enrollment/``, ``security/``, ``pki/local_ca.py``)
    """
    found: set[tuple[str, int]] = set()
    for path, numbers in added_lines(patch).items():
        if (
            not path.startswith(_NEW_LOCK_SCOPE)
            or Path(path).suffix != ".py"
            or path in _NEW_LOCK_ALLOWED_EXACT
            or path.startswith(_NEW_LOCK_ALLOWED_PREFIXES)
            or not numbers
        ):
            continue
        file = root / path
        if not file.is_file():
            continue
        source = file.read_text(encoding="utf-8")
        tree = ast.parse(source)
        docstrings: set[int] = set()
        for node in ast.walk(tree):
            if (
                isinstance(
                    node,
                    (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
                )
                and node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstrings.add(id(node.body[0].value))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and (
                    node.func.attr == "with_for_update"
                    or (
                        node.func.attr == "get"
                        and any(
                            keyword.arg == "with_for_update"
                            for keyword in node.keywords
                        )
                    )
                )
            ):
                if _span(node) & numbers and not _call_skips_locked(node):
                    found.add((path, node.lineno))
            elif (
                isinstance(node, (ast.Constant, ast.JoinedStr))
                and id(node) not in docstrings
            ):
                text = (
                    node.value
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)
                    else ast.unparse(node)
                    if isinstance(node, ast.JoinedStr)
                    else ""
                )
                if (
                    text
                    and (_span(node) & numbers)
                    and _NEW_LOCK_FORBIDDEN.search(text)
                ):
                    found.add((path, node.lineno))
    return [f"{path}:{number}" for path, number in sorted(found)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("patch", help="unified diff file")
    patch = Path(parser.parse_args().patch).read_text(encoding="utf-8")
    waits = defect_waits(patch)
    for site in waits:
        print(
            f"{site}: a Run/Switch phase handler must classify the cause before"
            " waiting: use `raise retry_later_unless_deterministic(...)` or"
            " `if is_definite(error): raise ...`",
            file=sys.stderr,
        )
    case_limits = case_order_limits(patch)
    for site in case_limits:
        print(
            f"{site}: order_by(case(...)).limit(...) cannot use an index and sorts"
            " every candidate row; use two index-range queries (> cursor, then <= cursor)",
            file=sys.stderr,
        )
    found = violations(patch)
    for site in found:
        print(
            f"{site}: exclude_none=True drops the nulls a contract may require;"
            f" keep them, or mark an output-only dump with '{MARKER}'",
            file=sys.stderr,
        )
    digests = inline_digest_patterns(patch)
    for site in digests:
        print(
            f"{site}: inline 64-hex digest pattern; use identifiers.py"
            " (Python) or the digest helper in vonk-agent-protocol/src/canonical.rs (Rust)",
            file=sys.stderr,
        )
    test_git = git_in_tests(patch)
    for site in test_git:
        print(
            f"{site}: tests never invoke git; pass explicit inputs or a fake binary on PATH",
            file=sys.stderr,
        )
    cross_clock = cross_clock_freshness(patch)
    for site in cross_clock:
        print(
            f"{site}: freshness must compare Controller receive times only,"
            " never an agent observed_at against a Controller timestamp",
            file=sys.stderr,
        )
    json_loads = raw_json_loads(patch)
    for site in json_loads:
        print(
            f"{site}: raw json.loads added outside strict_json.py;"
            " validate through strict_json / Pydantic contract models instead",
            file=sys.stderr,
        )
    sql_locks = new_sql_locks(patch)
    for site in sql_locks:
        print(
            f"{site}: new SQL row/table/advisory lock outside approved categories"
            " (skip_locked claims, startup migrations, enrollment/security edges);"
            " use conditional UPDATE or node_capacity CAS instead",
            file=sys.stderr,
        )
    return (
        1
        if found
        or waits
        or case_limits
        or digests
        or test_git
        or cross_clock
        or json_loads
        or sql_locks
        else 0
    )


if __name__ == "__main__":
    raise SystemExit(main())

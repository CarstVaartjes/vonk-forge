"""Only ``runs/states.py`` moves a run or rank state and writes ``stopped_at``.

Kept because a direct write skips the edge check, the route withdrawal or the
``stopped_at`` invariant, and no behaviour test sees the new writer until a
particular recovery path runs.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"
OWNER = "runs/states.py"
_MODELS = {"RecipeRun", "RunNode"}
_OWNED = {"state", "stopped_at"}


def _annotation_model(annotation: ast.expr | None) -> str | None:
    if isinstance(annotation, ast.Name) and annotation.id in _MODELS:
        return annotation.id
    return None


def _models_in_expression(expression: ast.AST) -> set[str]:
    """Model rows a session read, query or constructor in ``expression`` returns."""

    found: set[str] = set()
    for node in ast.walk(expression):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id[:1].isupper():
            found.add(node.func.id)
        if isinstance(node.func, ast.Attribute):
            if (
                node.func.attr == "get"
                and node.args
                and isinstance(node.args[0], ast.Name)
            ):
                found.add(node.args[0].id)
            if node.func.attr in {"scalar", "scalars", "one", "one_or_none"}:
                for argument in node.args:
                    for inner in ast.walk(argument):
                        if (
                            isinstance(inner, ast.Call)
                            and isinstance(inner.func, ast.Name)
                            and inner.func.id == "select"
                            and inner.args
                            and isinstance(inner.args[0], ast.Name)
                        ):
                            found.add(inner.args[0].id)
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "select"
            and node.args
            and isinstance(node.args[0], ast.Name)
        ):
            found.add(node.args[0].id)
    return found


def _infer(expression: ast.AST, env: dict[str, set[str]]) -> set[str]:
    if isinstance(expression, ast.Name):
        return set(env.get(expression.id, ()))
    return _models_in_expression(expression)


def _function_writes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[int]:
    env: dict[str, set[str]] = {}
    for argument in (
        function.args.posonlyargs + function.args.args + function.args.kwonlyargs
    ):
        model = _annotation_model(argument.annotation)
        if model is not None:
            env[argument.arg] = {model}

    statements = list(ast.walk(function))
    for _ in range(4):
        changed = False
        for node in statements:
            if isinstance(node, ast.Assign):
                targets = node.targets
                value = node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets = [node.target]
                value = node.value
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                targets = [node.target]
                value = node.iter
            else:
                continue
            inferred = _infer(value, env)
            if not inferred:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    previous = env.setdefault(target.id, set())
                    if not inferred <= previous:
                        previous.update(inferred)
                        changed = True
        if not changed:
            break

    lines: set[int] = set()
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _OWNED
            and isinstance(node.ctx, ast.Store)
            and isinstance(node.value, ast.Name)
            and env.get(node.value.id)
            and env[node.value.id] <= _MODELS
        ):
            lines.add(node.lineno)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "setattr" and len(node.args) >= 2:
                target, name = node.args[0], node.args[1]
                if (
                    isinstance(target, ast.Name)
                    and env.get(target.id)
                    and env[target.id] <= _MODELS
                    and isinstance(name, ast.Constant)
                    and name.value in _OWNED
                ):
                    lines.add(node.lineno)
            if node.func.id == "set_committed_value" and len(node.args) >= 2:
                target, name = node.args[0], node.args[1]
                if (
                    isinstance(target, ast.Name)
                    and env.get(target.id)
                    and env[target.id] <= _MODELS
                    and isinstance(name, ast.Constant)
                    and name.value in _OWNED
                ):
                    lines.add(node.lineno)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "values"
        ):
            updates_model = any(
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Name)
                and inner.func.id == "update"
                and inner.args
                and isinstance(inner.args[0], ast.Name)
                and inner.args[0].id in _MODELS
                for inner in ast.walk(node.func.value)
            )
            if updates_model and any(
                keyword.arg in _OWNED for keyword in node.keywords
            ):
                lines.add(node.lineno)
    return sorted(lines)


def run_transition_writes(source: str) -> list[int]:
    """Lines that directly write a RecipeRun/RunNode state or stopped_at."""

    tree = ast.parse(source)
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines.update(_function_writes(node))
    return sorted(lines)


def test_only_runs_states_writes_run_and_rank_transitions() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        if path.relative_to(SRC).as_posix() != OWNER
        for line in run_transition_writes(path.read_text(encoding="utf-8"))
    ]
    assert found == [], (
        "Move run and rank transitions through vonk_control.runs.states "
        "instead of writing state or stopped_at directly"
    )


def test_direct_run_state_and_stopped_at_writes_are_found() -> None:
    source = (
        "def f(session, run: RecipeRun, rank: RunNode, now):\n"
        "    run.state = RunState.STOPPED\n"
        "    rank.stopped_at = now\n"
        "    node = session.get(RunNode, rank.id)\n"
        "    node.state = RunState.FAILED\n"
        "    session.execute(update(RecipeRun).where(RecipeRun.id == run.id)\n"
        "        .values(state=RunState.RUNNING))\n"
        "    other = session.scalar(select(RunNode.id))\n"
        "    other.state = 'ignored: not a row model'\n"
    )
    assert run_transition_writes(source) == [2, 3, 5, 6]

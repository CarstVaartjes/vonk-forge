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


def _annotation_models(annotation: ast.expr | None) -> set[str]:
    if annotation is None:
        return set()
    return {
        node.id
        for node in ast.walk(annotation)
        if isinstance(node, ast.Name) and node.id in _MODELS
    }


def _select_tuple_models(expression: ast.AST) -> list[str] | None:
    """Ordered model names from ``select(ModelA, ModelB, ...)`` if present."""

    for node in ast.walk(expression):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "select"
            and len(node.args) >= 2
        ):
            return [arg.id if isinstance(arg, ast.Name) else "" for arg in node.args]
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


def _references_run_state(expression: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id == "RunState"
        for node in ast.walk(expression)
    )


def _is_owned_model(name: str, env: dict[str, set[str]]) -> bool:
    return bool(env.get(name)) and env[name] <= _MODELS


def _function_writes(function: ast.FunctionDef | ast.AsyncFunctionDef) -> list[int]:
    env: dict[str, set[str]] = {}
    for argument in (
        function.args.posonlyargs + function.args.args + function.args.kwonlyargs
    ):
        models = _annotation_models(argument.annotation)
        if models:
            env[argument.arg] = models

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
            tuple_models = _select_tuple_models(value)
            inferred = _infer(value, env)
            for target in targets:
                if isinstance(target, ast.Name) and inferred:
                    previous = env.setdefault(target.id, set())
                    if not inferred <= previous:
                        previous.update(inferred)
                        changed = True
                elif isinstance(target, ast.Tuple) and tuple_models is not None:
                    for elt, model in zip(target.elts, tuple_models, strict=False):
                        if isinstance(elt, ast.Name) and model:
                            previous = env.setdefault(elt.id, set())
                            if model not in previous:
                                previous.add(model)
                                changed = True
        if not changed:
            break

    lines: set[int] = set()
    for node in statements:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            assign_targets = (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
            rhs_is_run_state = node.value is not None and _references_run_state(
                node.value
            )
            for target in assign_targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr in _OWNED
                    and isinstance(target.ctx, ast.Store)
                    and (
                        target.attr == "stopped_at"
                        or rhs_is_run_state
                        or (
                            isinstance(target.value, ast.Name)
                            and _is_owned_model(target.value.id, env)
                        )
                    )
                ):
                    lines.add(target.lineno)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"setattr", "set_committed_value"}
            and len(node.args) >= 2
        ):
            target, name = node.args[0], node.args[1]
            if (
                isinstance(name, ast.Constant)
                and name.value in _OWNED
                and (
                    name.value == "stopped_at"
                    or (
                        isinstance(target, ast.Name) and _is_owned_model(target.id, env)
                    )
                )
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
        "def f(session, run: RecipeRun | None, ranks: Sequence[RunNode], now):\n"
        "    run.state = RunState.STOPPED\n"
        "    ranks[0].stopped_at = now\n"
        "    for rank in ranks:\n"
        "        rank.state = 'failed'\n"
        "    for r, n in session.execute(select(RecipeRun, RunNode)):\n"
        "        n.state = 'stopped'\n"
        "    mixed = session.get(InstallationNode, '1')\n"
        "    mixed = session.get(RunNode, '2')\n"
        "    mixed.state = RunState.FAILED\n"
        "    session.execute(update(RecipeRun).where(RecipeRun.id == run.id)\n"
        "        .values(state=RunState.RUNNING))\n"
        "    other = session.scalar(select(RunNode.id))\n"
        "    other.state = 'ignored: not a row model'\n"
    )
    assert run_transition_writes(source) == [2, 3, 5, 7, 10, 11]

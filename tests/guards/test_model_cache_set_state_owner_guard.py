"""Only ``model_cache/set_state.py`` writes ``ModelCacheSet.state``.

Kept because a direct write skips the live-operation rule: an in-flight word
then outlives the operation that owned it and periodic reconciliation cannot
tell downloading/verifying from a dead transfer (#3255).
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "control/src/vonk_control"
OWNER = "model_cache/states.py"
_MODELS = {"ModelCacheSet"}
_OWNED = {"state"}


def _annotation_models(annotation: ast.expr | None) -> set[str]:
    if annotation is None:
        return set()
    return {
        node.id
        for node in ast.walk(annotation)
        if isinstance(node, ast.Name) and node.id in _MODELS
    }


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


def _references_set_state(expression: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id == "ModelCacheSetState"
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
            inferred = _infer(value, env)
            for target in targets:
                if isinstance(target, ast.Name) and inferred:
                    previous = env.setdefault(target.id, set())
                    if not inferred <= previous:
                        previous.update(inferred)
                        changed = True
        if not changed:
            break

    lines: set[int] = set()
    for node in statements:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            assign_targets = (
                node.targets if isinstance(node, ast.Assign) else [node.target]
            )
            rhs_is_set_state = node.value is not None and _references_set_state(
                node.value
            )
            for target in assign_targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr in _OWNED
                    and isinstance(target.ctx, ast.Store)
                    and (
                        rhs_is_set_state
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
                and isinstance(target, ast.Name)
                and _is_owned_model(target.id, env)
            ):
                lines.add(node.lineno)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "ModelCacheSet"
            and any(keyword.arg in _OWNED for keyword in node.keywords)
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


def set_state_writes(source: str) -> list[int]:
    """Lines that directly write a ModelCacheSet state."""

    tree = ast.parse(source)
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines.update(_function_writes(node))
    return sorted(lines)


def test_only_set_state_writes_cache_set_state() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        if path.relative_to(SRC).as_posix() != OWNER
        for line in set_state_writes(path.read_text(encoding="utf-8"))
    ]
    assert found == [], (
        "Move model cache set state writes through "
        "vonk_control.model_cache.states.derive_set_state"
    )


def test_direct_cache_set_state_writes_are_found() -> None:
    source = (
        "def f(session, row: ModelCacheSet, other):\n"
        "    row.state = ModelCacheSetState.CACHED\n"
        "    other.state = ModelCacheSetState.CACHED\n"
        "    loaded = session.get(ModelCacheSet, 'x')\n"
        "    loaded.state = 'cached'\n"
        "    for item in session.scalars(select(ModelCacheSet)):\n"
        "        item.state = ModelCacheSetState.INCOMPLETE\n"
        "    session.execute(update(ModelCacheSet).values(state='cached'))\n"
        "    created = ModelCacheSet(state='incomplete')\n"
        "    setattr(row, 'state', 'cached')\n"
    )
    assert set_state_writes(source) == [2, 3, 5, 7, 8, 9, 10]

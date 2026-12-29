"""Shared AST scanner for single-owner ORM model field write guards."""

from __future__ import annotations

import ast
from collections.abc import Collection
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "control/src/vonk_control"


def _annotation_models(
    annotation: ast.expr | None, models: Collection[str]
) -> set[str]:
    if annotation is None:
        return set()
    return {
        node.id
        for node in ast.walk(annotation)
        if isinstance(node, ast.Name) and node.id in models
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


def _references_name(expression: ast.AST, symbol: str) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id == symbol
        for node in ast.walk(expression)
    )


def _is_owned_model(
    name: str, env: dict[str, set[str]], models: Collection[str]
) -> bool:
    return bool(env.get(name)) and env[name] <= set(models)


def _function_writes(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    models: set[str],
    owned_fields: set[str],
    state_enum: str,
    always_owned_fields: set[str],
    check_constructors: bool,
) -> list[int]:
    env: dict[str, set[str]] = {}
    for argument in (
        function.args.posonlyargs + function.args.args + function.args.kwonlyargs
    ):
        found_models = _annotation_models(argument.annotation, models)
        if found_models:
            env[argument.arg] = found_models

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
            rhs_is_state_enum = node.value is not None and _references_name(
                node.value, state_enum
            )
            for target in assign_targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr in owned_fields
                    and isinstance(target.ctx, ast.Store)
                    and (
                        target.attr in always_owned_fields
                        or rhs_is_state_enum
                        or (
                            isinstance(target.value, ast.Name)
                            and _is_owned_model(target.value.id, env, models)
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
                and name.value in owned_fields
                and (
                    name.value in always_owned_fields
                    or (
                        isinstance(target, ast.Name)
                        and _is_owned_model(target.id, env, models)
                    )
                )
            ):
                lines.add(node.lineno)
        if (
            check_constructors
            and isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in models
            and any(keyword.arg in owned_fields for keyword in node.keywords)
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
                and inner.args[0].id in models
                for inner in ast.walk(node.func.value)
            )
            if updates_model and any(
                keyword.arg in owned_fields for keyword in node.keywords
            ):
                lines.add(node.lineno)
    return sorted(lines)


def model_field_writes(
    source: str,
    *,
    models: Collection[str],
    owned_fields: Collection[str],
    state_enum: str,
    always_owned_fields: Collection[str] = (),
    check_constructors: bool = False,
) -> list[int]:
    """Lines that directly write an owned field on ``models``."""
    tree = ast.parse(source)
    lines: set[int] = set()
    model_set = set(models)
    owned_set = set(owned_fields)
    always_set = set(always_owned_fields)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines.update(
                _function_writes(
                    node,
                    models=model_set,
                    owned_fields=owned_set,
                    state_enum=state_enum,
                    always_owned_fields=always_set,
                    check_constructors=check_constructors,
                )
            )
    return sorted(lines)


def unauthorized_writes(
    *,
    owner: str,
    models: Collection[str],
    owned_fields: Collection[str],
    state_enum: str,
    always_owned_fields: Collection[str] = (),
    check_constructors: bool = False,
) -> list[str]:
    """``relative/path.py:line`` for every direct write outside ``owner``."""
    return [
        f"{path.relative_to(SRC)}:{line}"
        for path in sorted(SRC.rglob("*.py"))
        if path.relative_to(SRC).as_posix() != owner
        for line in model_field_writes(
            path.read_text(encoding="utf-8"),
            models=models,
            owned_fields=owned_fields,
            state_enum=state_enum,
            always_owned_fields=always_owned_fields,
            check_constructors=check_constructors,
        )
    ]

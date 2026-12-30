"""Wire fields with closed vocabularies are typed, never plain strings.

``*_code``, ``stage`` and ``state`` name a word from a closed set: an enum or a
literal, so a reader compares a typed member and the schema publishes the
tokens. A plain ``str`` there lets a free-text spelling become an identity and
pushes every consumer back to string comparison.
"""

from __future__ import annotations

import importlib
import pkgutil
import types
import typing
from collections.abc import Iterable

from pydantic import Field

import vonk_agent_protocol
from vonk_agent_protocol.wire_model import WireEnum, WireModel

# The result's error code is an operation-chosen code bounded by its schema
# pattern (``^[a-z][a-z0-9_.]{0,63}$``), not one shared closed vocabulary.
PATTERNED_CODES = frozenset({"AgentFailureResult.error_code"})


def _is_vocabulary_name(name: str) -> bool:
    return name in {"stage", "state"} or name.endswith("_code")


def _leaf(annotation: object) -> object:
    while True:
        if typing.get_origin(annotation) is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
        elif typing.get_origin(annotation) in {typing.Union, types.UnionType}:
            arguments = [
                item for item in typing.get_args(annotation) if item is not type(None)
            ]
            if len(arguments) != 1:
                return annotation
            annotation = arguments[0]
        else:
            return annotation


def _protocol_models() -> set[type[WireModel]]:
    for module in pkgutil.walk_packages(
        vonk_agent_protocol.__path__, f"{vonk_agent_protocol.__name__}."
    ):
        importlib.import_module(module.name)

    def descendants(model: type[WireModel]) -> Iterable[type[WireModel]]:
        for child in model.__subclasses__():
            yield child
            yield from descendants(child)

    return set(descendants(WireModel))


def untyped_vocabulary_fields(models: Iterable[type[WireModel]]) -> list[str]:
    """The plain-``str`` vocabulary fields on any of ``models``."""

    violations: list[str] = []
    for model in models:
        for name, field in model.model_fields.items():
            if not _is_vocabulary_name(name):
                continue
            qualified = f"{model.__name__}.{name}"
            if qualified in PATTERNED_CODES:
                continue
            if _leaf(field.annotation) is str:
                violations.append(qualified)
    return sorted(violations)


def test_no_wire_vocabulary_field_is_a_plain_string() -> None:
    """Catches a new ``stage``/``state``/``*_code`` field typed ``str``."""

    assert untyped_vocabulary_fields(_protocol_models()) == []


def test_the_guard_catches_a_plain_string_vocabulary_field() -> None:
    """Catches a guard that only inspects an allowlist or ignores optional str."""

    class PlainStage(WireModel):
        stage: str

    class OptionalCode(WireModel):
        helper_code: str | None = None

    class TypedState(WireModel):
        state: WireEnum
        stage: str | None = Field(default=None, max_length=16)

    assert untyped_vocabulary_fields([PlainStage, OptionalCode, TypedState]) == [
        "OptionalCode.helper_code",
        "PlainStage.stage",
        "TypedState.stage",
    ]

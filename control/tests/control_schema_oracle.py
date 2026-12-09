"""The canonical OpenAPI as a strict test oracle for Controller documents.

vonkctl reads Controller answers through its generated models, which refuse
only what the CLI needs refused. Strict conformance of the Controller's own
answers and of the documents the CLI sends is proven here, in CI, against the
generated ``control-openapi.json`` (approved 2026-12-08, VF-07).
"""

from __future__ import annotations

import json
import math
import re
from functools import cache
from importlib.resources import files

from jsonschema import Draft202012Validator, FormatChecker, validators
from jsonschema.exceptions import best_match

from cluster_profiles.control_client.errors import ControlClientError

_CONTROL_TYPE_CHECKER = Draft202012Validator.TYPE_CHECKER.redefine(
    "integer", lambda _checker, value: type(value) is int
).redefine(
    "number",
    lambda _checker, value: type(value) in (int, float) and math.isfinite(value),
)
_ControlValidator = validators.extend(
    Draft202012Validator, type_checker=_CONTROL_TYPE_CHECKER
)


@cache
def control_openapi() -> dict[str, object]:
    return json.loads(
        files("cluster_profiles.schemas").joinpath("control-openapi.json").read_text()
    )


def source_schema_validator(schema: dict[str, object]) -> Draft202012Validator:
    """Validate against an explicit schema graph with the canonical JSON token rules."""
    return _ControlValidator(schema, format_checker=FormatChecker())


def _path_pattern(template: str) -> re.Pattern[str]:
    escaped = re.escape(template)
    return re.compile(r"^" + re.sub(r"\\\{[^}]+\\\}", r"[^/]+", escaped) + r"$")


def operation(path: str, method: str) -> dict[str, object]:
    """The OpenAPI operation that serves ``method path``."""
    paths = control_openapi()["paths"]
    assert isinstance(paths, dict)
    for template, item in sorted(
        paths.items(), key=lambda entry: (entry[0].count("{"), -len(entry[0]))
    ):
        if _path_pattern(template).match(path) and method.lower() in item:
            return item[method.lower()]
    raise ControlClientError("control API route is not in the canonical schema")


def _validate(schema: object, document: object, message: str) -> None:
    rooted = {"components": control_openapi().get("components", {}), "allOf": [schema]}
    # A decoded document is JSON by construction; the round trip gives the
    # validator its recursive JSON type.
    instance = json.loads(json.dumps(document))
    error = best_match(source_schema_validator(rooted).iter_errors(instance))
    if error is not None:
        path = "".join(
            f"[{part}]" if isinstance(part, int) else f".{part}"
            for part in error.absolute_path
        )
        raise ControlClientError(f"{message}: ${path}: violates {error.validator}")


def validate_control_document(name: str, document: object) -> dict[str, object]:
    """``document`` itself, once it conforms to the named component schema."""
    if not isinstance(document, dict):
        raise ControlClientError(f"{name} must be a JSON object")
    _validate(
        {"$ref": f"#/components/schemas/{name}"},
        document,
        f"document does not match the canonical {name} contract",
    )
    return document


def validate_request(path: str, method: str, payload: object | None) -> None:
    """Hold one request the CLI sends to its route's OpenAPI request body."""
    body = operation(path, method).get("requestBody")
    if not isinstance(body, dict):
        if payload is not None:
            raise ControlClientError("control API request has no OpenAPI request body")
        return
    if payload is None:
        if body.get("required") is True:
            raise ControlClientError("control API request is missing its body")
        return
    _validate(
        body["content"]["application/json"]["schema"],
        payload,
        "control API request does not match the OpenAPI schema",
    )

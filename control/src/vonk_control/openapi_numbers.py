"""Post-process FastAPI's OpenAPI document: exact numbers and streamed records.

FastAPI 0.141.1 validates its document through a model whose numeric keywords
are ``float``: ``5`` is emitted as ``5.0`` and a bound above 2**53 is rounded,
so a client would accept u64 MAX + 1. ``install_canonical_openapi`` keeps
FastAPI's ``app.openapi()`` and then:

- registers the payload graphs of the streamed observations (``FleetSnapshot``,
  ``PlatformObservation``): an HTTP record carries a transfer envelope, the
  decoded payload is these models;
- copies numeric keywords (and ``const``/``enum``) back from FastAPI's own
  assembly before that model;
- describes each record of a streaming operation (``x-vonk-response-*-max-bytes``)
  by its record model instead of FastAPI's raw string, and keeps the declared
  JSON media type of its error responses.

Pydantic remains the schema owner; FastAPI owns route construction.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from fastapi import FastAPI, routing
from fastapi._compat import (
    get_definitions,
    get_flat_models_from_fields,
    get_model_name_map,
)
from fastapi.encoders import jsonable_encoder
from fastapi.openapi.models import Schema
from fastapi.openapi.utils import (
    _get_api_route_for_openapi,
    get_fields_from_routes,
    get_openapi_path,
)
from pydantic.json_schema import models_json_schema

from vonk_control.fleet_projection.common import FleetSnapshot
from vonk_control.observation.platform import PlatformObservation

_NUMERIC_KEYWORDS = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "const",
        "enum",
    }
)
_STREAM_MARKERS = (
    "x-vonk-response-record-max-bytes",
    "x-vonk-response-frame-max-bytes",
)


def install_canonical_openapi(app: FastAPI) -> None:
    """Use the same precise document for server docs and packaged consumers."""

    rendered = app.openapi

    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            document = rendered()
            # FastAPI cached its float-rounded document; never serve it.
            app.openapi_schema = None
            authored = _authored(app)
            raw = authored["components"]["schemas"]
            schemas = document["components"]["schemas"]
            _, payloads = models_json_schema(
                [
                    (FleetSnapshot, "serialization"),
                    (PlatformObservation, "serialization"),
                ],
                ref_template="#/components/schemas/{model}",
            )
            for name, definition in payloads["$defs"].items():
                if name not in raw:
                    raw[name] = definition
                    schemas[name] = jsonable_encoder(
                        Schema.model_validate(definition),
                        by_alias=True,
                        exclude_none=True,
                    )
            document["components"]["schemas"] = dict(sorted(schemas.items()))
            _restore_numeric_keywords(authored, document)
            for path in document["paths"].values():
                for operation in path.values():
                    _describe_stream_records(operation)
            app.openapi_schema = document
        return app.openapi_schema

    app.openapi = openapi


def _authored(app: FastAPI) -> dict[str, Any]:
    """FastAPI's components and paths before its float-typed document model."""

    fields = get_fields_from_routes(list(app.routes))
    names = get_model_name_map(get_flat_models_from_fields(fields, known_models=set()))
    mapping, definitions = get_definitions(
        fields=fields,
        model_name_map=names,
        separate_input_output_schemas=app.separate_input_output_schemas,
    )
    paths: dict[str, Any] = {}
    for context in routing.iter_route_contexts(app.routes):
        route = _get_api_route_for_openapi(context)
        if route is None:
            continue
        result = get_openapi_path(
            route=route,
            operation_ids=set(),
            model_name_map=names,
            field_mapping=mapping,
            separate_input_output_schemas=app.separate_input_output_schemas,
        )
        if result:
            paths.setdefault(route.path_format, {}).update(result[0])
    return {"components": {"schemas": definitions}, "paths": paths}


def _restore_numeric_keywords(raw: Any, rendered: Any) -> None:
    """Retain all authored numeric rules, at every schema/inline position."""
    if isinstance(raw, dict) and isinstance(rendered, dict):
        for key, value in raw.items():
            if key in _NUMERIC_KEYWORDS and key in rendered:
                rendered[key] = deepcopy(value)
            elif key in rendered:
                _restore_numeric_keywords(value, rendered[key])
    elif isinstance(raw, list) and isinstance(rendered, list):
        for original, item in zip(raw, rendered, strict=False):
            _restore_numeric_keywords(original, item)


def _describe_stream_records(operation: Any) -> None:
    """A streamed record is its record model; declared JSON errors stay JSON.

    FastAPI merges the record model into a raw ``{"type": "string"}`` under the
    stream media type and files every error model under that media type too.
    """
    if not isinstance(operation, dict) or not any(
        operation.get(marker) for marker in _STREAM_MARKERS
    ):
        return
    responses = operation["responses"]
    [(stream_media, record)] = responses["200"]["content"].items()
    record["schema"].pop("type")
    for status, response in responses.items():
        content = response.get("content", {})
        if status.isdigit() and int(status) >= 400 and len(content) > 1:
            schema = content.pop(stream_media)["schema"]
            for media in content.values():
                media["schema"] = deepcopy(schema)

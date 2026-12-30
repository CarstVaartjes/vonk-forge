"""Shared strict JSON boundary helpers for Pydantic wire models."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from copy import deepcopy
from dataclasses import fields, is_dataclass
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    RootModel,
    field_validator,
    model_validator,
)
from pydantic_core import CoreSchema, SchemaValidator, ValidationError, core_schema

from vonk_agent_protocol.identifiers import (
    DIGEST_PATTERN,
    UUID_PATTERN,
    Digest,
)

# RecipeRun owns generations in a PostgreSQL BIGINT column. The helper and
# agent carry that exact identity; their storage/argv representations must not
# impose a smaller integer domain.
MAX_RUN_GENERATION = 2**63 - 1
# The byte-capacity bound (16 TiB) shared by telemetry, inventory totals,
# display-memory, swap and host-tuning evidence; Rust reads it from the exported
# schema (build.rs).
MAX_TELEMETRY_CAPACITY_BYTES = 16 * 1024**4


def _check_literal_type(value: object, expected: tuple[Any, ...]) -> object:
    if any(type(item) in (bool, int, float) for item in expected) and not any(
        type(value) is type(item) and value == item for item in expected
    ):
        raise ValueError("literal must use its exact JSON scalar type")
    return value


def _wrap_numeric_literals(schema: CoreSchema) -> CoreSchema:
    if not isinstance(schema, dict):  # pyright: ignore[reportUnnecessaryIsInstance]  # the walk recurses into every nested dict, not only core schemas
        return schema
    if schema.get("type") == "literal":
        expected = tuple(schema.get("expected", ()))
        if any(type(item) in (bool, int, float) for item in expected):
            return core_schema.no_info_before_validator_function(
                lambda value: _check_literal_type(value, expected), schema
            )
        return schema
    for key, nested in tuple(schema.items()):
        if isinstance(nested, dict):
            schema[key] = _wrap_numeric_literals(cast(CoreSchema, nested))
        elif isinstance(nested, list):
            schema[key] = [
                _wrap_numeric_literals(cast(CoreSchema, item))
                if isinstance(item, dict)
                else item
                for item in nested
            ]
    return schema


def _bind_string_enum_values(schema: CoreSchema) -> CoreSchema:
    """Complete a string enum from its own member value in either mode.

    Pydantic's strict mode resolves a string enum field only from an enum
    *instance*; it rejects the member's own string, which its JSON mode and the
    published JSON Schema both accept.  A JSON consumer that decodes a body to
    Python objects before validating -- FastAPI does exactly that for
    ``body: Model`` parameters -- therefore refused a value the wire contract
    declares valid.  A truthful ``failure_kind`` in an agent result hit that
    edge, so the Controller answered HTTP 422 to every replay and the reporting
    agent lost its lease.

    Only an exact, already-declared member string is bound; every other value
    reaches Pydantic's own enum error unchanged, so this narrows the mode
    difference without weakening the contract.
    """

    if not isinstance(schema, dict):  # pyright: ignore[reportUnnecessaryIsInstance]  # the walk recurses into every nested dict, not only core schemas
        return schema
    if schema.get("type") == "enum" and schema.get("sub_type") == "str":
        enum_type = cast(type[StrEnum], schema.get("cls"))
        members: frozenset[object] = frozenset(schema.get("members", ()))

        def bind_member(value: object) -> object:
            if type(value) is str and value in members:
                return enum_type(value)
            return value

        return core_schema.no_info_before_validator_function(bind_member, schema)
    for key, nested in tuple(schema.items()):
        if isinstance(nested, dict):
            schema[key] = _bind_string_enum_values(cast(CoreSchema, nested))
        elif isinstance(nested, list):
            schema[key] = [
                _bind_string_enum_values(cast(CoreSchema, item))
                if isinstance(item, dict)
                else item
                for item in nested
            ]
    return schema


#: Scalar types whose JSON value is a string that strict Python mode refuses.
JSON_STRING_SCALARS = frozenset({"uuid", "datetime"})
#: Marks a scalar schema already bound by :func:`_bind_json_string_scalars`.
JSON_STRING_BOUND = "vonk_json_string_bound"


def _bind_json_string_scalars(schema: CoreSchema) -> CoreSchema:
    """Read a UUID or timestamp from its JSON string in either mode.

    Strict Python mode accepts only a ``UUID``/``datetime`` instance, so a body
    decoded to Python objects before validation (FastAPI does that for
    ``body: Model``; so does every wrap validator, in either mode) refused the
    string the wire contract declares.  An agent result whose page-cache
    report carried a UUID and a timestamp lost all of its failure diagnostics
    that way (2026-10-27).  An exact ``str`` is parsed by the same scalar
    schema in JSON mode, so both modes accept exactly what the JSON contract
    does; any other value reaches Pydantic's own error unchanged.
    """

    if not isinstance(schema, dict):  # pyright: ignore[reportUnnecessaryIsInstance]  # the walk recurses into every nested dict, not only core schemas
        return schema
    metadata = schema.get("metadata")
    if isinstance(metadata, dict) and metadata.get(JSON_STRING_BOUND):
        return schema
    scalar = schema.get("type")
    if isinstance(scalar, str) and scalar in JSON_STRING_SCALARS:  # pyright: ignore[reportUnnecessaryIsInstance]  # the walk recurses into every nested dict, not only core schemas
        json_mode = SchemaValidator(deepcopy(schema))

        def bind_string(value: object) -> object:
            if type(value) is not str:
                return value
            try:
                return json_mode.validate_json(json.dumps(value), strict=True)
            except ValidationError:
                return value

        return core_schema.no_info_before_validator_function(
            bind_string, schema, metadata={JSON_STRING_BOUND: True}
        )
    for key, nested in tuple(schema.items()):
        if isinstance(nested, dict):
            schema[key] = _bind_json_string_scalars(cast(CoreSchema, nested))
        elif isinstance(nested, list):
            schema[key] = [
                _bind_json_string_scalars(cast(CoreSchema, item))
                if isinstance(item, dict)
                else item
                for item in nested
            ]
    return schema


def typed_tag() -> Any:
    """Mark a union member's tag so the Rust generator types it.

    A tag is a required ``Literal`` field.  The schema keeps its ``const``; the
    marker tells ``vonk-wire-codegen`` to declare a one-variant enum for it
    instead of a free string, so a generated constructor cannot build a member
    whose tag disagrees with its shape.
    """

    return Field(json_schema_extra={"x-vonk-typed-tag": True})


class WireEnum(StrEnum):
    """A closed word set that validates from its own member string in every mode.

    :func:`_bind_string_enum_values` completes an enum field only when the
    field's schema carries the enum inline; a field that refers to an enum
    already defined elsewhere in the schema graph keeps Pydantic's strict
    instance-only check, and the Controller's body decoding (which hands the
    model Python objects) would refuse a member string the wire contract
    declares valid.  Binding at the enum itself covers every referring field.
    """

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return _bind_string_enum_values(handler(source_type))


class StrictJSONModel(BaseModel):
    """Hold the JSON scalar rules that Pydantic's modes disagree about.

    Pydantic's strict mode still accepts ``True`` and ``1.0`` for
    ``Literal[1]`` because they compare equal to ``1`` in Python, so wire
    models require an exact type/value match.  In the other direction strict
    mode rejects a string enum's own member string when the input was decoded
    to Python objects, so a declared member string is bound here once for every
    mode, and so is a UUID's or timestamp's JSON string.  Numeric/enum
    coercion beyond those rules remains Pydantic's responsibility.
    """

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source_type: Any, handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        # Once the class is built its stored schema is this hook's own result.
        # Reuse it, as Pydantic does for models without the hook: otherwise
        # every route, field and nested reference regenerates and deep-copies
        # the complete model schema again.
        # (A class still being built holds a placeholder that is not a dict.)
        built = cls.__dict__.get("__pydantic_core_schema__")
        if source_type is cls and isinstance(built, dict):
            return cast(CoreSchema, built)
        return _bind_json_string_scalars(
            _bind_string_enum_values(
                _wrap_numeric_literals(deepcopy(handler(source_type)))
            )
        )


class WireModel(StrictJSONModel, Mapping[str, Any]):
    """Immutable JSON message with exact structure and scalar types."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    def __getitem__(self, key: str) -> Any:
        if key in self.__class__.model_fields:
            return getattr(self, key)
        try:
            return (self.model_extra or {})[key]
        except (KeyError, TypeError):
            raise KeyError(key) from None

    def __iter__(self) -> Iterator[str]:  # pyright: ignore[reportIncompatibleMethodOverride]  # Mapping[str, Any] iterates keys, not BaseModel's (name, value) pairs
        # Mapping iteration exposes explicitly supplied fields. Canonical wire
        # serialization separately applies the model-aware default/null policy.
        declared = (
            name
            for name in self.__class__.model_fields
            if name in self.model_fields_set
        )
        extras = iter(self.model_extra or {})
        return iter((*declared, *extras))

    def __len__(self) -> int:
        return len(self.model_fields_set) + len(self.model_extra or {})


class AgentProtocolError(ValueError):
    """A protocol message is invalid or outside the agent trust boundary."""


CanonicalUUID = Annotated[
    str,
    Field(
        strict=True,
        min_length=36,
        max_length=36,
        pattern=UUID_PATTERN,
        json_schema_extra={"format": "uuid"},
    ),
]
DigestText = Annotated[
    str,
    Field(strict=True, pattern=DIGEST_PATTERN),
]


def canonical_message(value: Any) -> bytes:
    """Encode a protocol value with deterministic UTF-8 JSON."""
    try:
        return json.dumps(
            _to_wire(value),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise AgentProtocolError("message must contain JSON values") from error


def _model_field_to_wire(original: Any, serialized: Any) -> Any:
    """Retain nested model metadata after Pydantic applies field serializers."""
    if isinstance(original, RootModel):
        return _model_field_to_wire(original.root, serialized)
    if isinstance(original, BaseModel) and isinstance(serialized, Mapping):
        return _model_to_wire(original, serialized)
    if isinstance(original, Mapping) and isinstance(serialized, Mapping):
        return {
            str(key): _model_field_to_wire(original[key], item)
            for key, item in serialized.items()
        }
    if isinstance(original, (tuple, list)) and isinstance(serialized, (tuple, list)):
        return [
            _model_field_to_wire(source, item)
            for source, item in zip(original, serialized, strict=True)
        ]
    return _to_wire(serialized)


def _model_to_wire(value: BaseModel, document: Mapping[str, Any]) -> dict[str, Any]:
    fields = {
        (field.serialization_alias or name)
        if value.model_config.get("serialize_by_alias", False)
        else name: (name, field)
        for name, field in type(value).model_fields.items()
    }
    result = {}
    for name, item in document.items():
        declared = fields.get(name)
        if declared is not None:
            attribute, field = declared
            if not field.is_required() and field.default is None and item is None:
                continue
            result[name] = _model_field_to_wire(getattr(value, attribute), item)
        else:
            # Declared extension data has its own meaning; null is not absence.
            result[name] = _to_wire(item)
    return result


def _to_wire(value: Any) -> Any:
    if isinstance(value, RootModel):
        return _model_field_to_wire(value.root, value.model_dump(mode="json"))
    if isinstance(value, BaseModel):
        return _model_to_wire(value, value.model_dump(mode="json"))
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _to_wire(getattr(value, field.name)) for field in fields(value)
        }
    if isinstance(value, Mapping):
        return {str(key): _to_wire(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_to_wire(item) for item in value]
    return value


def strict_json_datetime(value: object) -> object:
    """Parse a JSON string timestamp for a ``datetime`` field in strict mode."""

    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError("timestamp is invalid") from error
    return value


# The spelling rule of a failure code whose vocabulary is open: a stored
# failure body carries codes from several enums (the agent's ``FailureCode``,
# Controller-side codes) and from agents older than those enums, and the
# Controller's operator failure evidence repeats them.  A field with one closed
# producer vocabulary is typed by that enum instead.
ERROR_CODE_PATTERN = r"^[a-z][a-z0-9_.]{0,63}$"

ErrorCode = Annotated[str, Field(pattern=ERROR_CODE_PATTERN)]


class OperationCheckpoint(WireModel):
    """Restart-safe cursor identifying a durable operation unit."""

    key: str = Field(min_length=1, max_length=128)
    sequence: int = Field(strict=True, ge=0)
    cursor: str | None = Field(default=None, max_length=512)
    digest: Digest | None = None


class NetworkFetch(WireModel):
    """What an attempt received over the network: never present or resumed bytes."""

    bytes: int = Field(strict=True, ge=0)
    # The span from the first to the last received byte; zero for one chunk.
    seconds: float = Field(strict=True, ge=0)


class OperationMemberState(WireEnum):
    """The persisted state word of one member of an operation."""

    QUEUED = "queued"
    PENDING = "pending"
    RUNNING = "running"
    OBSERVING = "observing"
    BACKOFF = "backoff"
    ACCEPTED = "accepted"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"
    UNCERTAIN = "uncertain"
    UNKNOWN = "unknown"


class OperationMemberProgress(WireModel):
    """Progress for one node, rank, shard, or other operation member."""

    member_id: str = Field(min_length=1, max_length=128)
    phase: str = Field(min_length=1, max_length=80)
    kind: str | None = Field(default=None, min_length=1, max_length=80)
    object_sha256: Digest | None = None
    completed_bytes: int = Field(default=0, strict=True, ge=0)
    total_bytes: int | None = Field(default=None, strict=True, ge=0)
    bytes_per_second: float | None = Field(default=None, strict=True, ge=0, le=10**15)
    eta_seconds: float | None = Field(default=None, strict=True, ge=0, le=10**9)
    smoothed_bytes_per_second: float | None = Field(
        default=None, strict=True, ge=0, le=10**15
    )
    completed_items: int | None = Field(default=None, strict=True, ge=0)
    total_items: int | None = Field(default=None, strict=True, ge=0)
    elapsed_seconds: float | None = Field(default=None, strict=True, ge=0)
    observed_at: str | None = Field(default=None, max_length=64)
    last_progress_at: str | None = Field(default=None, max_length=64)
    activity: Literal["active", "waiting", "possibly_stalled"] | None = None
    state: OperationMemberState = OperationMemberState.RUNNING

    @field_validator("observed_at", "last_progress_at")
    @classmethod
    def timestamp_has_timezone(cls, value: str | None) -> str | None:
        if value is not None and datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("progress timestamp must include a timezone")
        return value

    @model_validator(mode="after")
    def totals_are_consistent(self) -> OperationMemberProgress:
        # Transfer observations may outgrow an earlier estimate, including
        # bytes accumulated across phases. They never invalidate the operation.
        if self.total_bytes is not None:
            object.__setattr__(
                self, "total_bytes", max(self.total_bytes, self.completed_bytes)
            )
        if (
            self.total_items is not None
            and (self.completed_items or 0) > self.total_items
        ):
            raise ValueError("completed items cannot exceed total items")
        return self


class OperationProgress(WireModel):
    """Canonical durable progress payload shared by Controller and agents.

    completed_bytes measures transferred bytes across phases (including Docker
    pulls); it is not an artifact-availability receipt. completed_items counts
    completed objects only. Subprocess observations use activity_sequence.
    """

    phase: str = Field(min_length=1, max_length=80)
    kind: str | None = Field(default=None, min_length=1, max_length=80)
    object_sha256: Digest | None = None
    completed_bytes: int = Field(default=0, strict=True, ge=0)
    total_bytes: int | None = Field(default=None, strict=True, ge=0)
    total_bytes_known: bool = False
    bytes_per_second: float | None = Field(default=None, strict=True, ge=0, le=10**15)
    eta_seconds: float | None = Field(default=None, strict=True, ge=0, le=10**9)
    smoothed_bytes_per_second: float | None = Field(
        default=None, strict=True, ge=0, le=10**15
    )
    completed_items: int | None = Field(default=None, strict=True, ge=0)
    total_items: int | None = Field(default=None, strict=True, ge=0)
    elapsed_seconds: float | None = Field(default=None, strict=True, ge=0)
    # Only an object transfer reports what it fetched over the network.
    fetched: NetworkFetch | None = None
    observed_at: str | None = Field(default=None, max_length=64)
    last_progress_at: str | None = Field(default=None, max_length=64)
    activity: Literal["active", "waiting", "possibly_stalled"] | None = None
    # An opaque monotonic observation sequence, not transferred bytes or items.
    activity_sequence: int | None = Field(default=None, strict=True, ge=0)
    checkpoint: OperationCheckpoint | None = None
    members: list[OperationMemberProgress] = Field(
        default_factory=list, max_length=1024
    )

    @field_validator("observed_at", "last_progress_at")
    @classmethod
    def timestamp_has_timezone(cls, value: str | None) -> str | None:
        if value is not None and datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("progress timestamp must include a timezone")
        return value

    @model_validator(mode="after")
    def totals_are_explicit_and_consistent(self) -> OperationProgress:
        if self.total_bytes_known != (self.total_bytes is not None):
            raise ValueError(
                "total_bytes_known must be false when total_bytes is unknown and true when present"
            )
        # Transfer observations may outgrow an earlier estimate, including
        # bytes accumulated across phases. They never invalidate the operation.
        if self.total_bytes is not None:
            object.__setattr__(
                self, "total_bytes", max(self.total_bytes, self.completed_bytes)
            )
        if (
            self.total_items is not None
            and (self.completed_items or 0) > self.total_items
        ):
            raise ValueError("completed items cannot exceed total items")
        member_ids = [member.member_id for member in self.members]
        if len(member_ids) != len(set(member_ids)):
            raise ValueError("operation progress members must be unique")
        return self


def normalize_operation_progress(value: Mapping[str, object]) -> dict[str, object]:
    """Validate progress and retain every meaningful declared default."""

    return json.loads(canonical_message(OperationProgress.model_validate(value)))


__all__ = [
    "ERROR_CODE_PATTERN",
    "AgentProtocolError",
    "CanonicalUUID",
    "DigestText",
    "ErrorCode",
    "NetworkFetch",
    "OperationCheckpoint",
    "OperationMemberProgress",
    "OperationProgress",
    "StrictJSONModel",
    "WireEnum",
    "WireModel",
    "canonical_message",
    "normalize_operation_progress",
    "typed_tag",
]

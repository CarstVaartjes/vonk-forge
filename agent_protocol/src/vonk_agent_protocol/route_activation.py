"""Canonical schema-2 activation receipt shared with the LiteLLM supervisor."""

from __future__ import annotations

import hashlib
import json
import uuid
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

if TYPE_CHECKING:
    from vonk_agent_protocol.identifiers import DIGEST_BODY_PATTERN, Digest
    from vonk_agent_protocol.route_activation_words import ActivationState
else:
    try:
        from vonk_agent_protocol.route_activation_words import ActivationState
    except ImportError:  # loaded standalone by the LiteLLM supervisor, beside its words
        from route_activation_words import ActivationState

    try:
        from vonk_agent_protocol.identifiers import DIGEST_BODY_PATTERN, Digest
    except (
        ImportError
    ):  # loaded standalone by the LiteLLM supervisor, beside identifiers
        from identifiers import DIGEST_BODY_PATTERN, Digest


# One route transition includes old-child shutdown, all new-child startup work,
# and a bounded margin for polling, health requests and acknowledgement I/O.
ROUTE_SHUTDOWN_SECONDS = 30
ROUTE_KILL_REAP_SECONDS = 5
ROUTE_STARTUP_SECONDS = 120
ROUTE_ACTIVATION_MARGIN_SECONDS = 15
ROUTE_ACK_TIMEOUT_SECONDS = (
    ROUTE_SHUTDOWN_SECONDS + ROUTE_STARTUP_SECONDS + ROUTE_ACTIVATION_MARGIN_SECONDS
)
ROUTE_EVIDENCE_MAX_AGE_SECONDS = 120


class SupervisorPhase(StrEnum):
    """What one supervisor acknowledgement proves about its exact activation.

    ``drained``: every child that loaded an older activation has exited and only
    this one can start, so nothing serves a route it removed. ``ready``: a live
    child loaded it and answered health. Ready implies drained.
    """

    DRAINED = "drained"
    READY = "ready"


class SupervisorAcknowledgement(BaseModel):
    """The supervisor acknowledging one exact route activation.

    A ``ready`` acknowledgement names its live child; a ``drained`` one has no
    child yet. The canonical bytes leave out default values, so a ready
    acknowledgement keeps the exact bytes it had before ``phase`` existed and
    an older Controller, which forbids the ``phase`` key, keeps waiting for
    the ready acknowledgement instead of mistaking a drained one for it.
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal[1]
    acknowledged_at: str
    activation_sha256: Digest
    # Popen.pid is the native signed pid_t; route identities are stored in the
    # Controller's PostgreSQL BIGINT route-generation column.
    child_pid: Annotated[int, Field(gt=0, le=2**31 - 1)] | None = None
    generation: Annotated[int, Field(gt=0, le=2**63 - 1)]
    litellm_sha256: Digest
    phase: SupervisorPhase = SupervisorPhase.READY
    state: ActivationState

    @field_validator("schema_version", mode="before")
    @classmethod
    def exact_schema(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("acknowledgement schema must be integer 1")
        return value

    @model_validator(mode="after")
    def child_matches_phase(self) -> SupervisorAcknowledgement:
        if (self.phase is SupervisorPhase.READY) != (self.child_pid is not None):
            raise ValueError("only a ready acknowledgement names its live child")
        return self

    def satisfies(self, required: SupervisorPhase) -> bool:
        return (
            self.phase is SupervisorPhase.READY or required is SupervisorPhase.DRAINED
        )

    def canonical_bytes(self) -> bytes:
        return (
            json.dumps(
                self.model_dump(exclude_defaults=True),
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode()


class ActivationManifest(BaseModel):
    """The facts one route generation's ``manifest.json`` records."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal[2]
    generation: Annotated[int, Field(gt=0, le=2**63 - 1)]
    state: ActivationState
    authority_id: str
    plan_digest: Digest
    evidence_set_digest: Digest
    routes_sha256: Digest
    litellm_sha256: Digest

    @field_validator("schema_version", mode="before")
    @classmethod
    def exact_schema(cls, value: object) -> object:
        if type(value) is not int or value != 2:
            raise ValueError("activation schema must be integer 2")
        return value

    @field_validator("authority_id")
    @classmethod
    def canonical_authority(cls, value: str) -> str:
        if str(uuid.UUID(value)) != value:
            raise ValueError("activation authority must be a canonical UUID")
        return value

    def canonical_bytes(self) -> bytes:
        return (
            json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":")) + "\n"
        ).encode()

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.canonical_bytes()).hexdigest()


class ActivationMarker(ActivationManifest):
    directory: Annotated[str, Field(pattern=rf"^[0-9]{{8}}-{DIGEST_BODY_PATTERN}$")]
    manifest_sha256: Digest

    def manifest_document(self) -> ActivationManifest:
        return ActivationManifest.model_validate(
            self.model_dump(exclude={"directory", "manifest_sha256"})
        )

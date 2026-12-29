"""Local retention delegation; no arbitrary privileged filesystem paths."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field

from vonk_agent_protocol.identifiers import Digest
from vonk_agent_protocol.wire_model import WireEnum, WireModel


class StoragePolicy(WireModel):
    """Exported with the wire graph: the Controller, the agent and the helper's
    swap file share this one low-space line."""

    # A Spark or the NAS is short of storage below this share of its capacity.
    low_free_percent: Literal[10] = 10


STORAGE_POLICY = StoragePolicy()


class CompileCacheModels(WireModel):
    """The model objects a helper compile-cache key was built from.

    Disposable: the helper writes it beside the key's bytes at each launch and
    removes the key once any listed model file digest has left the Spark's
    model store. An unreadable record means keep.
    """

    sha256: list[Digest] = Field(min_length=1, max_length=4096)


class CompileCacheObservation(WireModel):
    """The helper's latest freeable compile-cache measurement for the agent.

    Published read-only in the helper data root so the unprivileged agent can
    report bytes it cannot read itself. ``None`` means the helper could not
    measure (for example, container mounts were unavailable).
    """

    unused_bytes: Annotated[int, Field(ge=0, le=16 * 1024**4)] | None = None


class AgentRetainedStore(WireEnum):
    RUNS = "runs"
    INSTALLATIONS = "installations"


class AgentStoreRemovalRequest(WireModel):
    """An already eligible agent-owned scope, bound to its filesystem identity.

    The local agent peer may remove disposable store bytes, never a container.
    The helper independently refuses mounted scopes and concurrent launches.
    """

    request_id: UUID
    store: AgentRetainedStore
    scope_id: UUID
    device: Annotated[int, Field(ge=0, le=2**64 - 1)]
    inode: Annotated[int, Field(ge=0, le=2**64 - 1)]


class StoreRetentionFailure(WireModel):
    """The first unresolved removal in a pass; other stores keep progressing."""

    path: Annotated[str, Field(min_length=1, max_length=4096)]
    diagnostic: Annotated[str, Field(min_length=1, max_length=1024)]
    retry_after_seconds: Annotated[int, Field(gt=0, le=3600)] = 60

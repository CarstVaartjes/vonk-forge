"""What refused work needs free, as the worker's storage reclaimer sees it.

Work that is refused for lack of disk (a profile load, an install, a build, a
model download) says how much free space it needs on one Spark or on the NAS.
The reclaimer in the same worker frees it by removing what nothing uses, and
the refused work finds the space on its next ordinary retry. A demand is only a
request: it lapses on its own unless the refused work repeats it, so nothing
durable can be left behind by work that went away, and the reclaimer measures
free space itself rather than trusting a number that has aged.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from vonk_agent_protocol.reason_codes.resources import StorageDemandCode
from vonk_agent_protocol.reason_codes.runs import RunSwitchCode
from vonk_control.settings import STORAGE_DEMAND_TTL_SECONDS
from vonk_control.worker.memory_contract import WorkerMemoryComponent

_LOGGER = logging.getLogger(__name__)

NAS_MODELS = "nas:model"
NAS_IMAGES = "nas:image"


def spark_scope(node_id: str) -> str:
    return f"spark:{node_id}"


@dataclass(frozen=True, slots=True)
class StorageDemand:
    scope: str
    #: Free bytes the refused work needs on that scope to be admitted.
    required_free_bytes: int
    source: str
    subject: str
    reason: str
    requested_at: datetime
    #: The Spark inventory report ``required_free_bytes`` was measured against
    #: (its ``received_at``), when the caller had one. The demand itself stays
    #: active across newer reports until the scope's free space settles it or
    #: the TTL expires. ``None`` for a demand that did not name a report.
    measured_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class StorageRelief:
    """What a waiting load can say about the space it needs."""

    code: str
    needed_bytes: int
    freeable_bytes: int
    detail: str
    #: Eviction is paused after removals that freed far less than promised: a
    #: wait that ends by itself, not a final answer.
    paused: bool = False
    #: Fresh capacity report after any removal has settled, stamped with the
    #: Controller's receive time (never the Spark's observation clock). None
    #: means the collector cannot yet certify a final measured capacity verdict.
    inventory_observed_at: datetime | None = None


class SparkSpaceRequest(Protocol):
    """Ask for ``missing_bytes`` more free space on one Spark for work refused
    for lack of it; the storage collector's ``request_spark_space``."""

    def __call__(
        self,
        node_id: str,
        missing_bytes: int,
        *,
        source: str,
        subject: str,
        reason: str,
    ) -> datetime | None: ...


STORAGE_EVICTING = StorageDemandCode.EVICTING
STORAGE_INSUFFICIENT = StorageDemandCode.INSUFFICIENT_AFTER_EVICTION
STORAGE_EVICTION_TIMED_OUT = StorageDemandCode.EVICTION_TIMED_OUT

#: Every blocker code a disk/storage wait can carry: the plan's own disk
#: refusals and the collector's answers.
STORAGE_WAIT_CODES = frozenset(
    {
        RunSwitchCode.INSUFFICIENT_DISK,
        RunSwitchCode.DISK_EVICTION_PLANNED,
        STORAGE_EVICTING,
        STORAGE_EVICTION_TIMED_OUT,
        STORAGE_INSUFFICIENT,
    }
)


class StorageDemands:
    """Thread-safe register of unexpired demands, one per (scope, source, subject)."""

    def __init__(
        self, clock: Callable[[], datetime], *, ttl: timedelta | None = None
    ) -> None:

        self._clock = clock
        self._ttl = ttl or timedelta(seconds=STORAGE_DEMAND_TTL_SECONDS)
        self._lock = threading.Lock()
        self._items: dict[tuple[str, str, str], StorageDemand] = {}
        self._on_new: Callable[[StorageDemand], None] | None = None

    def on_new(self, callback: Callable[[StorageDemand], None]) -> None:
        """Call ``callback`` when a demand arrives under a key not held yet.

        A refusal that asks again every few seconds replaces its held demand and
        does not call it again, so a retrying load cannot spin the collector.
        """

        self._on_new = callback

    def request(
        self,
        scope: str,
        required_free_bytes: int,
        *,
        source: str,
        subject: str = "",
        reason: str,
        measured_at: datetime | None = None,
    ) -> None:
        """Ask for free space. Refused work never fails because it asked.

        A Spark demand names the inventory report it was measured against
        (``measured_at``), through the collector's ``request_spark_space``:
        refused here without it. It stays active until newer free space covers
        it or its TTL expires.
        """

        if scope.startswith(spark_scope("")) and measured_at is None:
            raise ValueError(
                "a Spark demand holds against one inventory report: "
                "ask through the collector's request_spark_space"
            )
        if required_free_bytes <= 0:
            return
        try:
            demand = StorageDemand(
                scope,
                int(required_free_bytes),
                source,
                subject,
                reason,
                self._clock(),
                measured_at,
            )
            with self._lock:
                key = (scope, source, subject)
                is_new = key not in self._items
                self._items[key] = demand
            if is_new and self._on_new is not None:
                self._on_new(demand)
        except Exception:  # asking for space is best effort
            _LOGGER.warning("could not record a storage demand", exc_info=True)

    def memory_footprint(self) -> dict[WorkerMemoryComponent, int]:
        with self._lock:
            return {WorkerMemoryComponent.STORAGE_DEMANDS: len(self._items)}

    def active(self) -> list[StorageDemand]:
        now = self._clock()
        with self._lock:
            for key, demand in list(self._items.items()):
                if now - demand.requested_at > self._ttl:
                    del self._items[key]
            return sorted(
                self._items.values(),
                key=lambda item: (item.scope, item.source, item.subject),
            )

    def settle(self, scope: str, free_bytes: int) -> None:
        """Drop every demand on ``scope`` that its free space now covers."""

        with self._lock:
            for key, demand in list(self._items.items()):
                if demand.scope == scope and demand.required_free_bytes <= free_bytes:
                    del self._items[key]


__all__ = [
    "NAS_IMAGES",
    "NAS_MODELS",
    "STORAGE_EVICTING",
    "STORAGE_EVICTION_TIMED_OUT",
    "STORAGE_INSUFFICIENT",
    "STORAGE_WAIT_CODES",
    "SparkSpaceRequest",
    "StorageDemand",
    "StorageDemands",
    "StorageRelief",
    "spark_scope",
]

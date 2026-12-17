"""Unused storage collection: pressure concerns."""

from __future__ import annotations

import math
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from vonk_agent_protocol.lifecycle_vocabulary import WaitReason
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_agent_protocol.state_machines import InstallationState
from vonk_control.artifact_jobs.lifecycle import (
    ArtifactIdentity,
    ArtifactLifecycleError,
    lock_reference_gates,
)
from vonk_control.capabilities import CapabilityUnavailableError
from vonk_control.exact_integer_storage import DecimalIntegerOrderKey
from vonk_control.inventory.repository import INVENTORY_MAX_AGE
from vonk_control.logging import log_event
from vonk_control.models.cache import ArtifactLifecycleGate, ModelCacheSet
from vonk_control.models.execution import InstallationNode, RecipeInstallation
from vonk_control.runtime_image_preparation.contracts import (
    RuntimeImagePreparationError,
)
from vonk_control.storage_demands import (
    NAS_IMAGES,
    NAS_MODELS,
    StorageDemand,
    spark_scope,
)
from vonk_control.unused_storage_collection.common import (
    _LOGGER,
    _RECEIPT_SUFFIX,
    _eviction_order,
    _Kept,
    _Stopping,
)
from vonk_control.unused_storage_collection.evidence import (
    StorageItemKind,
    _CollectorEvidence,
    _DueRemovalTarget,
    _Item,
    _Outcome,
    _Pressure,
    _Round,
)
from vonk_control.unused_storage_collection.references import (
    _code,
    _latest_snapshots,
    _model_removal_in_flight,
    _spark_settling,
)
from vonk_control.waits.persisted import schedule_wait, wait_due

if TYPE_CHECKING:
    from vonk_control.unused_storage_collection.service import UnusedStorageCollector


def _pressures(self: UnusedStorageCollector, now: datetime) -> list[_Pressure]:

    demands = self._demands.active() if self._demands is not None else []
    pressures: list[_Pressure] = []
    with self._sessions() as session:
        largest_install = (
            session.scalar(select(func.max(InstallationNode.required_bytes))) or 0
        )
        # Canonical decimal magnitude sorts by length then byte order.
        # Return one typed integer, never materialize the whole inventory.
        largest_set = (
            session.scalar(
                select(ModelCacheSet.expected_bytes)
                .order_by(
                    func.length(ModelCacheSet.expected_bytes).desc(),
                    DecimalIntegerOrderKey(ModelCacheSet.expected_bytes).desc(),
                )
                .limit(1)
            )
            or 0
        )
        snapshots = _latest_snapshots(session)
    for node_id, (free, total, received) in sorted(snapshots.items()):
        if now - received > INVENTORY_MAX_AGE:
            continue
        scope = spark_scope(node_id)
        pressure = self._pressure(
            scope,
            node_id,
            free,
            total,
            received,
            largest_install,
            # A target measured against an earlier report is stale: what that
            # report counted free (unused model files) may since be linked or
            # protected, so it would ask for more than the work lacks. The work
            # renews it against the next report while it still waits.
            [
                demand
                for demand in demands
                if demand.scope == scope and demand.measured_at in (None, received)
            ],
        )
        if pressure is not None:
            pressures.append(pressure)
    for scope, path, kinds in self._nas_filesystems():
        try:
            total, free = self._disk_usage(path)
        except OSError:
            continue
        wanted = {
            *([NAS_MODELS] if "model" in kinds else []),
            *([NAS_IMAGES] if "image" in kinds else []),
        }
        pressure = self._pressure(
            scope,
            None,
            free,
            total,
            None,
            largest_set,
            [demand for demand in demands if demand.scope in wanted],
        )
        if pressure is not None:
            pressures.append(pressure)
    return pressures


def _pressure(
    self: UnusedStorageCollector,
    scope: str,
    node_id: str | None,
    free: int,
    total: int,
    observed: datetime | None,
    largest: int,
    demands: list[StorageDemand],
) -> _Pressure | None:

    mark = min(
        max(math.ceil(total * self._low_free_fraction), largest),
        math.ceil(total * self._low_free_cap_fraction),
    )
    reserve = max(self._reserve_floor_bytes, math.ceil(total * self._reserve_fraction))
    if self._demands is not None:
        self._demands.settle(scope, free)
    wanted = max((demand.required_free_bytes for demand in demands), default=0)
    line_shortfall = max(0, mark - free)
    if wanted > free:
        # The refused work's own gap, the one relief told it it waits for: the
        # low-space line below it is a reason to free more, never a reason to
        # free nothing for the work that asked.
        shortfall = wanted - free
        why = "refused: " + "; ".join(
            sorted({f"{demand.source} {demand.reason}" for demand in demands})
        )
        demanded = True
    elif line_shortfall:
        shortfall = line_shortfall
        why = f"free space {free} is below the {mark}-byte low-space line"
        demanded = False
    else:
        return None
    return _Pressure(
        scope,
        node_id,
        free,
        total,
        observed,
        shortfall,
        max(shortfall, line_shortfall) + reserve,
        why,
        demanded,
        line_shortfall,
        line_shortfall + reserve if line_shortfall else 0,
    )


def _nas_filesystems(
    self: UnusedStorageCollector,
) -> list[tuple[str, Path, frozenset[str]]]:
    roots: list[tuple[Path, str]] = []
    if self._model_cache is not None and self._model_cache_root is not None:
        roots.append((self._model_cache_root, "model"))
    if self._images is not None and self._image_cache is not None:
        roots.append((self._image_cache, "image"))
    by_device: dict[int, list[tuple[Path, str]]] = defaultdict(list)
    for root, kind in roots:
        try:
            by_device[root.stat().st_dev].append((root, kind))
        except OSError:
            continue
    result: list[tuple[str, Path, frozenset[str]]] = []
    for members in by_device.values():
        kinds = frozenset(kind for _root, kind in members)
        scope = "nas" if len(by_device) == 1 else f"nas:{min(kinds)}"
        result.append((scope, members[0][0], kinds))
    return result


def _relieve(
    self: UnusedStorageCollector,
    pressure: _Pressure,
    evidence: _CollectorEvidence,
    kept: Counter[str],
    attempted: dict[tuple[str, str], bool],
) -> _Outcome:

    now = self._clock()
    outcome = _Outcome(pressure.scope, pressure.why, pressure.shortfall, "evicting")
    with self._sessions() as session:
        if pressure.node_id is not None and pressure.observed_at is not None:
            settling = _spark_settling(session, pressure.node_id, pressure.observed_at)
            items = self._spark_items(
                session, pressure.node_id, evidence.reference, kept
            )
        else:
            settling = _model_removal_in_flight(session)
            items = self._nas_items(session, evidence, kept)
    outcome.freeable = sum(item.freeable for item in items)
    if settling:
        outcome.outcome = "waiting"
        return outcome
    self._check_round(pressure, now)
    paused = self._paused_until.get(pressure.scope)
    if paused is not None and now < paused:
        outcome.outcome = "paused"
        return outcome
    unmet = pressure.demanded and outcome.freeable < pressure.shortfall
    if unmet and not pressure.line_shortfall:
        # Removing part of it would cost cached items and still not admit
        # the work that asked, and nothing else is short.
        outcome.outcome = "insufficient_after_eviction"
        return outcome
    # Below the low-space line, eviction goes on toward the line even when the
    # refused work cannot be met (the co-located services need the line either
    # way), and stops there: more would cost cached items and still not admit it.
    target = pressure.line_need if unmet else pressure.need
    ordered = _eviction_order(items)
    queued = 0
    reached = False
    measured_removal = 0
    for item in ordered:
        if queued >= target or outcome.stopping:
            # A failed run's Stop must land before more is judged needed.
            break
        done = attempted.get((item.kind, item.key))
        if done is None:
            done = self._remove_within_budget(
                item, kept, outcome.removed, attempted, reached=reached
            )
            if done is None:
                continue
            reached = True
        if done:
            queued += item.freeable
            # Shared objects stay in the model store until the agent's LRU
            # relieves pressure. Uninstall promises only its private bytes.
            measured_removal += (
                item.private if pressure.node_id is not None else item.freeable
            )
        if (item.kind, item.key) in self._stopping:
            # Also when another Spark's pass in this sweep queued the Stop.
            outcome.stopping = True
    outcome.estimated_freed = measured_removal
    if outcome.removed["image"]:
        self._reclaim_blobs()
    if measured_removal:
        self._rounds[pressure.scope] = _Round(measured_removal, pressure.free)
        if unmet:
            outcome.outcome = "insufficient_after_eviction"  # for the remainder
    elif pressure.demanded and not outcome.stopping:
        outcome.outcome = "insufficient_after_eviction"
    elif not outcome.stopping:  # else evicting: removal follows the Stop
        outcome.outcome = "nothing_removable"
    return outcome


def _remove_within_budget(
    self: UnusedStorageCollector,
    item: _Item,
    kept: Counter[str],
    removed: Counter[str],
    attempted: dict[tuple[str, str], bool],
    *,
    reached: bool,
) -> bool | None:
    """Remove ``item`` and record it; None when the pass's attempt budget is spent.

    One budget serves the whole pass and counts only time spent in removal
    attempts, never an inventory: a scope's first attempt always runs, later
    ones get what remains.
    """

    if reached and self._removal_seconds > self._budget_seconds:
        kept[f"{item.kind}: sweep budget"] += 1
        return None
    started = time.monotonic()
    try:
        done = attempted[(item.kind, item.key)] = self._remove(
            item, kept, removed, attempted
        )
    finally:
        self._removal_seconds += time.monotonic() - started
    return done


def _check_round(
    self: UnusedStorageCollector, pressure: _Pressure, now: datetime
) -> None:
    """Compare what the last round promised with the free space now measured."""

    round_ = self._rounds.pop(pressure.scope, None)
    if round_ is None or round_.estimated <= 0:
        return
    freed = pressure.free - round_.free_before
    if freed * 2 >= round_.estimated:
        return
    self._paused_until[pressure.scope] = now + self._cooldown
    log_event(
        _LOGGER,
        "unused_storage.ineffective",
        service="control-worker",
        scope=pressure.scope,
        estimated_freed_bytes=round_.estimated,
        freed_bytes=max(0, freed),
        paused_until=self._paused_until[pressure.scope].isoformat(),
    )


def _remove(
    self: UnusedStorageCollector,
    item: _Item | _DueRemovalTarget,
    kept: Counter[str],
    removed: Counter[str],
    attempted: dict[tuple[str, str], bool],
) -> bool:
    """Remove one item; False when anything still keeps it."""

    label = "image receipt" if item.kind == "image" else item.kind
    group_key = (item.kind, item.key)
    done = 0
    # Installations have no artifact gate; every other kind maps to one.
    artifact_kind = (
        "runtime-image"
        if item.kind == "image"
        else "model-set"
        if item.kind == "model-set"
        else "model-object"
    )
    for member in item.members:
        key = (item.kind, member)
        attempted[key] = False
        with self._sessions() as session:
            if item.kind == StorageItemKind.INSTALLATION:
                wait_owner = session.get(RecipeInstallation, member)
            else:
                wait_owner = session.get(ArtifactLifecycleGate, (artifact_kind, member))
            retry_at = wait_due(wait_owner) if wait_owner is not None else None
        if retry_at is not None and self._clock() < retry_at:
            kept[f"{label}: deferred until {retry_at.isoformat()}"] += 1
            break
        try:
            if item.kind == "installation":
                self._uninstall(member, item.members)
            elif item.kind == "image":
                assert self._image_cache is not None
                self._remove_receipt(
                    member, self._image_cache / f"{member}{_RECEIPT_SUFFIX}"
                )
            elif item.kind == "model-set":
                self._remove_model_set(member)
            else:
                self._remove_model(member)
        except _Kept as why:
            kept[f"{label}: {why}"] += 1
            if isinstance(why, _Stopping):
                self._stopping.add(group_key)
            else:
                self._refused[group_key] = str(why)
            break
        except UnknownOutcomeError as error:
            # The failed member is retained and discovered again by the
            # next sweep. Other eligible items continue in this pass.
            retry_at = self._clock() + self._scan_interval
            with self._sessions.begin() as session:
                if item.kind == StorageItemKind.INSTALLATION:
                    wait_owner = session.get(RecipeInstallation, member)
                else:
                    (wait_owner,) = lock_reference_gates(
                        session,
                        [ArtifactIdentity(artifact_kind, member)],
                        now=self._clock(),
                    )
                if wait_owner is not None:
                    schedule_wait(
                        wait_owner,
                        retry_at,
                        now=self._clock(),
                        reason=WaitReason.CLEANUP_UNCONFIRMED,
                    )
            kept[f"{label}: deferred {_code(error)}"] += 1
            log_event(
                _LOGGER,
                "unused_storage.deferred",
                service="control-worker",
                kind=item.kind,
                record_id=member,
                code=_code(error),
                detail=str(error),
                next_attempt_at=retry_at.isoformat(),
            )
            break
        except (
            KeyError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
            SQLAlchemyError,
            ArtifactLifecycleError,
            RuntimeImagePreparationError,
            CapabilityUnavailableError,
        ) as error:
            kept[f"{label}: refused {_code(error)}"] += 1
            self._refused[group_key] = f"refused {_code(error)}"
            log_event(
                _LOGGER,
                "unused_storage.refused",
                service="control-worker",
                kind=item.kind,
                record_id=member,
                code=_code(error),
                detail=str(error)[:256],
            )
            break
        # The removal returned, but an installation can still be uninstalling.
        # Clear its retry only after the normal owner confirms settlement.
        with self._sessions.begin() as session:
            if item.kind == StorageItemKind.INSTALLATION:
                completed_owner = session.get(RecipeInstallation, member)
                settled = (
                    completed_owner is not None
                    and completed_owner.state == InstallationState.UNINSTALLED
                )
            else:
                completed_owner = session.get(
                    ArtifactLifecycleGate, (artifact_kind, member)
                )
                settled = True
            if (
                completed_owner is not None
                and settled
                and wait_due(completed_owner) == retry_at
            ):
                schedule_wait(completed_owner, None)
        attempted[key] = True
        done += 1
        removed["model" if item.kind == "model-set" else item.kind] += 1
        log_event(
            _LOGGER,
            "unused_storage.removing",
            service="control-worker",
            kind=item.kind,
            record_id=member,
        )
    return done == len(item.members)


def _reclaim_blobs(self: UnusedStorageCollector) -> None:

    if self._image_blobs is None:
        return
    try:
        self._image_blobs.collect()
    except (
        CapabilityUnavailableError,
        OSError,
        RuntimeError,
        SQLAlchemyError,
    ) as error:
        log_event(
            _LOGGER,
            "unused_storage.refused",
            service="control-worker",
            kind="image-blobs",
            code=_code(error),
            detail=str(error)[:256],
        )

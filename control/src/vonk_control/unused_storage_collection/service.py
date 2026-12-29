"""Unused storage collection: service concerns."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from vonk_control.image_store.oci import IMAGE_CACHE_DIRECTORY
from vonk_control.inventory.repository import INVENTORY_MAX_AGE
from vonk_control.logging import log_event
from vonk_control.models.cache import ArtifactLifecycleGate
from vonk_control.models.execution import InstallationNode, RecipeInstallation
from vonk_control.runtime_image_preparation.storage import FilesystemRuntimeImageStorage
from vonk_control.settings import (
    STORAGE_EVICTION_RESERVE_FLOOR_BYTES,
    STORAGE_EVICTION_RESERVE_FRACTION,
    STORAGE_INEFFECTIVE_COOLDOWN_SECONDS,
    STORAGE_LOW_FREE_CAP_FRACTION,
    STORAGE_LOW_FREE_FRACTION,
    STORAGE_SCAN_INTERVAL_SECONDS,
)
from vonk_control.storage_demands import (
    NAS_IMAGES,
    NAS_MODELS,
    STORAGE_EVICTING,
    STORAGE_INSUFFICIENT,
    StorageDemand,
    StorageDemands,
    StorageRelief,
    spark_scope,
)
from vonk_control.unused_storage_collection.common import (
    _COLLECTABLE_STATES,
    _HOLDING_STATES,
    _KEPT_WORDS,
    _LOGGER,
    SWEEP_BUDGET_SECONDS,
    EvictionCapacity,
    ImageBlobReclaimer,
    InstallationRemoval,
    Swept,
    UnusedModelRemoval,
    _disk_usage,
    _eviction_sentence,
    _freeable_in_order,
    _kept_sentence,
    _model_objects,
)
from vonk_control.unused_storage_collection.evidence import (
    StorageItemKind,
    _CollectorEvidence,
    _DueRemovalTarget,
    _Evidence,
    _Item,
    _Outcome,
    _Round,
)
from vonk_control.unused_storage_collection.pressure import (
    _check_round,
    _nas_filesystems,
    _pressure,
    _pressures,
    _reclaim_blobs,
    _relieve,
    _remove,
    _remove_within_budget,
)
from vonk_control.unused_storage_collection.protected_objects import (
    protected_model_objects,
)
from vonk_control.unused_storage_collection.references import (
    _installation_kept,
    _installation_last_used,
    _installation_pointing,
    _latest_snapshots,
    _spark_settling,
)
from vonk_control.unused_storage_collection.removal import (
    _damaged_manifest_bytes,
    _image_items,
    _model_items,
    _nas_items,
    _remove_model,
    _remove_model_set,
    _remove_receipt,
    _stop_failed_runs,
    _uninstall,
)
from vonk_control.waits.persisted import read_wait, schedule_wait, wait_due
from vonk_control.worker.memory_contract import WorkerMemoryComponent


class UnusedStorageCollector:
    """Expires unused non-model assets; evicts model files only under disk pressure."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        clock: Callable[[], datetime],
        lifecycle: InstallationRemoval,
        image_cache_root: Path | None = None,
        images: FilesystemRuntimeImageStorage | None = None,
        model_cache_root: Path | None = None,
        model_cache: UnusedModelRemoval | None = None,
        image_blobs: ImageBlobReclaimer | None = None,
        demands: StorageDemands | None = None,
        budget_seconds: float = SWEEP_BUDGET_SECONDS,
        disk_usage: Callable[[Path], tuple[int, int]] = _disk_usage,
        low_free_fraction: float = STORAGE_LOW_FREE_FRACTION,
        low_free_cap_fraction: float = STORAGE_LOW_FREE_CAP_FRACTION,
        reserve_fraction: float = STORAGE_EVICTION_RESERVE_FRACTION,
        reserve_floor_bytes: int = STORAGE_EVICTION_RESERVE_FLOOR_BYTES,
        scan_interval: timedelta = timedelta(seconds=STORAGE_SCAN_INTERVAL_SECONDS),
        cooldown: timedelta = timedelta(seconds=STORAGE_INEFFECTIVE_COOLDOWN_SECONDS),
    ) -> None:

        if (images is None) != (image_cache_root is None):
            raise ValueError("image_cache_root and images are given together")
        self._sessions = sessions
        self._clock = clock
        self._lifecycle = lifecycle
        # The caller owns image-store availability (the worker passes its
        # guarded capability); construction touches no filesystem.
        self._images = images
        self._image_cache = (
            image_cache_root / IMAGE_CACHE_DIRECTORY
            if image_cache_root is not None
            else None
        )
        self._model_cache_root = model_cache_root
        self._model_cache = model_cache
        self._image_blobs = image_blobs
        self._demands = demands
        if demands is not None:
            demands.on_new(self._wake_for)
        self._budget_seconds = budget_seconds
        self._disk_usage = disk_usage
        self._low_free_fraction = low_free_fraction
        self._low_free_cap_fraction = low_free_cap_fraction
        self._reserve_fraction = reserve_fraction
        self._reserve_floor_bytes = reserve_floor_bytes
        self._scan_interval = scan_interval
        self._cooldown = cooldown
        self._due_at: datetime | None = None
        self._removal_seconds = 0.0
        self._rounds: dict[str, _Round] = {}
        self._paused_until: dict[str, datetime] = {}
        self._last_outcome: dict[str, str] = {}
        #: Items this pass tried and could not remove, and why: relief does not
        #: promise their space to a waiting load until a pass removes them.
        self._refused: dict[tuple[str, str], str] = {}
        #: Items whose failed run's Stop this sweep queued.
        self._stopping: set[tuple[str, str]] = set()

    def _wake_for(self, demand: StorageDemand) -> None:
        """A refused NAS demand is looked at on the next tick, not the next scan."""

        if demand.scope in (NAS_IMAGES, NAS_MODELS):
            self._due_at = self._clock()

    def memory_footprint(self) -> dict[WorkerMemoryComponent, int]:
        return {WorkerMemoryComponent.STORAGE_COLLECTION_ROUNDS: len(self._rounds)}

    def tick(self) -> bool:
        """Look at free space at most once per scan; True when anything was removed."""

        now = self._clock()
        if self._due_at is not None and now < self._due_at:
            return False
        self._due_at = now + self._scan_interval
        try:
            result = self.collect()
        except SQLAlchemyError as error:
            # A database fault proves nothing unused; try again next scan.
            log_event(
                _LOGGER,
                "unused_storage.sweep_failed",
                service="control-worker",
                code=type(error).__name__,
            )
            return False
        return bool(result.installations or result.images or result.models)

    def _next_scan_after_attempt(
        self, owner: RecipeInstallation | ArtifactLifecycleGate | None
    ) -> None:
        """Leave an unresolved wait due at the next scan, not the next pass."""

        if owner is None or read_wait(owner) is None:
            return
        due = wait_due(owner)
        now = self._clock()
        if due is not None and due <= now:
            schedule_wait(owner, now + self._scan_interval, now=now)

    def redrive_installation(self, installation_id: str) -> bool:

        with self._sessions() as session:
            row = session.get(RecipeInstallation, installation_id)
            if row is None or read_wait(row) is None:
                return False
        progressed = self._remove(
            _DueRemovalTarget(
                StorageItemKind.INSTALLATION, installation_id, (installation_id,)
            ),
            Counter(),
            Counter(),
            {},
        )
        with self._sessions.begin() as session:
            row = session.get(RecipeInstallation, installation_id)
            self._next_scan_after_attempt(row)
        return progressed

    def redrive_artifact(self, artifact_kind: str, digest: str) -> bool:

        kinds = {
            "runtime-image": StorageItemKind.IMAGE,
            "model-set": StorageItemKind.MODEL_SET,
            "model-object": StorageItemKind.MODEL,
        }
        progressed = self._remove(
            _DueRemovalTarget(kinds[artifact_kind], digest, (digest,)),
            Counter(),
            Counter(),
            {},
        )
        with self._sessions.begin() as session:
            gate = session.get(ArtifactLifecycleGate, (artifact_kind, digest))
            self._next_scan_after_attempt(gate)
        return progressed

    def collect(self) -> Swept:
        """One pass: relieve disk pressure and expire unused non-model assets."""

        now = self._clock()
        self._stopping.clear()
        self._refused.clear()
        self._removal_seconds = 0.0
        pressures = self._pressures(now)
        with self._sessions() as session:
            evidence = _CollectorEvidence.read(session, now)
        kept: Counter[str] = Counter()
        # An installation on two Sparks is one removal for both of them.
        attempted: dict[tuple[str, str], bool] = {}
        outcomes = [
            self._relieve(pressure, evidence, kept, attempted) for pressure in pressures
        ]
        expired = self._expire(evidence, kept, attempted)
        if expired.removed.total():
            outcomes.append(expired)
        if any("sweep budget" in reason for reason in kept):
            self._due_at = now  # continue on the next worker pass
        removed: Counter[str] = Counter()
        for outcome in outcomes:
            removed.update(outcome.removed)
        # One line per pass that did something or whose answer changed, so a
        # Spark that stays short and waiting does not repeat itself every scan.
        changed = [
            outcome
            for outcome in outcomes
            if outcome.removed.total()
            or self._last_outcome.get(outcome.scope) != outcome.outcome
        ]
        self._last_outcome = {outcome.scope: outcome.outcome for outcome in outcomes}
        if changed:
            log_event(
                _LOGGER,
                "unused_storage.eviction_pass",
                service="control-worker",
                scopes=[outcome.line() for outcome in changed],
                kept=dict(kept),
            )
        return Swept(
            removed["installation"],
            removed["image"],
            removed["model"],
            dict(kept),
            tuple(outcome.line() for outcome in outcomes),
        )

    def _expire(
        self,
        evidence: _CollectorEvidence,
        kept: Counter[str],
        attempted: dict[tuple[str, str], bool],
    ) -> _Outcome:
        """Expire non-model assets even without pressure, including zero-byte installs.

        Judge installations independently: a live installation sharing a model
        does not keep an unused installation's metadata or runtime cache.
        The uninstall plan explicitly retains the shared model objects.
        """
        outcome = _Outcome(
            "expiry", "unused for more than 24 hours", 0, STORAGE_EVICTING
        )
        with self._sessions() as session:
            items = []
            for installation_id in session.scalars(
                select(RecipeInstallation.id).where(
                    RecipeInstallation.state.in_(_COLLECTABLE_STATES)
                )
            ):
                last_used = _installation_last_used(session, installation_id)
                if last_used >= evidence.reference.cutoff:
                    continue
                reason = _installation_kept(
                    session, installation_id, evidence.reference
                )
                if reason is not None:
                    continue
                items.append(
                    _Item(
                        "installation",
                        installation_id,
                        (installation_id,),
                        last_used,
                        False,
                        0,
                    )
                )
            items.extend(
                item
                for item in self._image_items(evidence, Counter())
                if not item.recent and item.last_used < evidence.reference.cutoff
            )
        reached = False
        for item in items:
            if (item.kind, item.key) in attempted:
                continue
            if (
                self._remove_within_budget(
                    item, kept, outcome.removed, attempted, reached=reached
                )
                is None
            ):
                continue
            reached = True
        if outcome.removed["image"]:
            self._reclaim_blobs()
        return outcome

    def request_spark_space(
        self,
        node_id: str,
        missing_bytes: int,
        *,
        source: str,
        subject: str,
        reason: str,
    ) -> datetime | None:
        """Ask for ``missing_bytes`` more free space on a Spark for work refused
        for lack of it.

        ``missing_bytes`` is the work's own shortfall, as its admission measured
        it: admission alone knows which unused model files the work cannot
        count (its own), so the collector does not measure it again. The demand
        asks for that much beyond the free space the Spark's latest report
        shows; it stays active across newer reports until its required free
        space is reached or it expires. Returns that report's time, or ``None``
        when nothing is missing or the Spark's free space cannot be read. Never
        fails the work.
        """

        if missing_bytes <= 0:
            return None
        try:
            with self._sessions() as session:
                return self._request_spark_space(
                    session,
                    node_id,
                    missing_bytes,
                    self._clock(),
                    source=source,
                    subject=subject,
                    reason=reason,
                )
        except SQLAlchemyError:
            return None

    def _request_spark_space(
        self,
        session: Session,
        node_id: str,
        missing_bytes: int,
        now: datetime,
        *,
        source: str,
        subject: str,
        reason: str,
    ) -> datetime | None:
        """``request_spark_space`` in the caller's session."""

        snapshot = _latest_snapshots(session, node_id).get(node_id)
        if snapshot is None or now - snapshot[2] > INVENTORY_MAX_AGE:
            return None
        if self._demands is not None:
            self._demands.request(
                spark_scope(node_id),
                snapshot[0] + missing_bytes,
                source=source,
                subject=subject,
                reason=reason,
                measured_at=snapshot[2],
            )
        return snapshot[2]

    def relief_for_spark(
        self,
        node_id: str,
        missing_bytes: int,
        *,
        source: str,
        subject: str,
        reason: str,
    ) -> StorageRelief | None:
        """Ask for free space on a Spark for work that was refused for lack of
        it (``request_spark_space``), and say what eviction can do.

        Returns what to tell the waiting work: that unused installations are
        being removed (``storage.evicting``), or that all of them together would
        not be enough (``storage.insufficient_after_eviction``). ``None`` when
        nothing is missing or the Spark's free space cannot be read.
        """

        if missing_bytes <= 0:
            return None
        scope = spark_scope(node_id)
        shortfall = missing_bytes
        now = self._clock()
        try:
            with self._sessions() as session:
                measured_at = self._request_spark_space(
                    session,
                    node_id,
                    missing_bytes,
                    now,
                    source=source,
                    subject=subject,
                    reason=reason,
                )
                if measured_at is None:
                    return None
                evidence = _Evidence.read(session, now)
                kept_bytes: Counter[str] = Counter()
                items = self._spark_items(
                    session, node_id, evidence, Counter(), kept_bytes, self._refused
                )
                settling = _spark_settling(session, node_id, measured_at)
        except SQLAlchemyError:
            return None
        freeable = sum(item.freeable for item in items)
        paused = self._paused_until.get(scope)
        paused = paused if paused is not None and now < paused else None
        if settling and freeable < shortfall and paused is None:
            # What this collector queued (a removal, or the Stop of a failed
            # run before one) has not shown in a report yet; it may be what
            # frees the space, so the work waits for the next measurement.
            code = STORAGE_EVICTING
            detail = (
                f"Needs {shortfall} more free bytes on this Spark; waiting for "
                "the last removal to finish before measuring again."
            )
        elif freeable >= shortfall and paused is None:
            code = STORAGE_EVICTING
            detail = (
                f"Needs {shortfall} more free bytes on this Spark; "
                f"{freeable} bytes of unused installations can be removed: "
                + _eviction_sentence(items, shortfall)
                + ", least recently used first"
                + (" (waiting for the last removal to finish)." if settling else ".")
            )
        else:
            code = STORAGE_INSUFFICIENT
            detail = (
                f"Needs {shortfall} more free bytes on this Spark; only "
                f"{freeable} bytes of unused installations can be removed"
                + (
                    "; the last removals freed far less than expected, so "
                    "removal is paused"
                    if paused is not None
                    else ""
                )
                + ". "
                + _kept_sentence(kept_bytes)
                + "The agent will check unused model objects and runtime images "
                "against this demand. A settled post-demand inventory resolves "
                "admission; if capacity is still insufficient, review another placement."
            )
        return StorageRelief(
            code,
            shortfall,
            freeable,
            detail,
            paused=paused is not None,
            inventory_observed_at=None if settling else measured_at,
        )

    @staticmethod
    def _spark_items(
        session: Session,
        node_id: str,
        evidence: _Evidence,
        kept: Counter[str],
        kept_bytes: Counter[str] | None = None,
        refused: Mapping[tuple[str, str], str] | None = None,
    ) -> list[_Item]:

        rows = session.execute(
            select(
                RecipeInstallation.id,
                RecipeInstallation.state,
                RecipeInstallation.model_content_sha256,
                RecipeInstallation.model_artifact_set_sha256,
                InstallationNode.installed_bytes,
            )
            .join(
                InstallationNode,
                InstallationNode.installation_id == RecipeInstallation.id,
            )
            .where(
                InstallationNode.node_id == node_id,
                RecipeInstallation.state.in_(_HOLDING_STATES),
            )
        ).all()
        groups: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
        group_sets: dict[str, set[str]] = defaultdict(set)
        for installation_id, state, model, model_set, installed in rows:
            # One model's files are shared by every installation of it on a
            # Spark, so only removing all of them frees them.
            key = model or f"installation:{installation_id}"
            groups[key].append((installation_id, state, installed))
            if model_set is not None:
                group_sets[key].add(model_set)
        # The files each group links: those of the model sets its installations
        # run. Two Model revisions of the same files share one set, so their
        # installations share its files exactly.
        set_objects = _model_objects(
            session, {value for sets in group_sets.values() for value in sets}
        )
        objects: dict[str, dict[str, int]] = {
            key: {
                digest: size
                for value in sorted(sets)
                for digest, size in set_objects.get(value, {}).items()
            }
            for key, sets in group_sets.items()
        }
        # Which groups link each shared object, kept groups included: an object
        # a group that stays still links is not freed by removing the others.
        holders: dict[str, set[str]] = defaultdict(set)
        try:
            protected = protected_model_objects(session, evidence.operations)
        except ValueError:
            # Unknown: promise only private bytes (the agent keeps using its
            # last stored retention request, so it may free more).
            protected = {digest for found in objects.values() for digest in found}
        for key in groups:
            for digest in objects.get(key, {}):
                holders[digest].add(key)
                if digest in protected:
                    # Live work keeps this object on the Spark; the agent is
                    # told the same set.
                    holders[digest].add(f"protected:{digest}")
        candidates: list[_Item] = []
        for key, members in sorted(groups.items()):
            reasons = {
                installation_id: (
                    _installation_kept(session, installation_id, evidence)
                    if state in _COLLECTABLE_STATES
                    else "not installed"
                )
                for installation_id, state, _installed in members
            }
            if any(reason is not None for reason in reasons.values()):
                for reason in reasons.values():
                    kept[
                        f"installation: {reason or 'model shared with one in use'}"
                    ] += 1
                if kept_bytes is not None:
                    why = next(
                        reason for reason in reasons.values() if reason is not None
                    )
                    kept_bytes[_KEPT_WORDS.get(why, why)] += max(
                        installed for _id, _state, installed in members
                    )
                continue
            installed = max(installed for _id, _state, installed in members)
            failed = (refused or {}).get(("installation", key))
            if failed is not None:
                # Its removal was just tried and did not happen: it holds
                # its files, so they are not space a waiting load can count on.
                if kept_bytes is not None:
                    kept_bytes[f"their removal failed ({failed})"] += installed
                continue
            if installed <= 0:
                kept["installation: holds no bytes"] += len(members)
                continue
            shared = objects.get(key, {})
            last_used = max(
                _installation_last_used(session, installation_id)
                for installation_id, _state, _installed in members
            )
            profiles = sorted(
                {
                    name
                    for installation_id, _state, _installed in members
                    for name in _installation_pointing(
                        session, installation_id, evidence, evidence.pointers
                    )
                }
            )
            candidates.append(
                _Item(
                    "installation",
                    key,
                    tuple(sorted(installation_id for installation_id, *_ in members)),
                    last_used,
                    last_used > evidence.cutoff,
                    installed,
                    tuple(profiles),
                    tuple(sorted(shared.items())),
                    # What is not a model object (runtime files, private copies)
                    # goes with the installation alone.
                    max(0, installed - sum(shared.values())),
                )
            )
        return _freeable_in_order(candidates, holders, kept, kept_bytes)

    _pressures = _pressures
    _pressure = _pressure
    _nas_filesystems = _nas_filesystems
    _relieve = _relieve
    _remove_within_budget = _remove_within_budget
    _check_round = _check_round
    _remove = _remove
    _reclaim_blobs = _reclaim_blobs
    _uninstall = _uninstall
    _stop_failed_runs = _stop_failed_runs
    _nas_items = _nas_items
    _image_items = _image_items
    _damaged_manifest_bytes = _damaged_manifest_bytes
    _remove_receipt = _remove_receipt
    _model_items = _model_items
    _remove_model_set = _remove_model_set
    _remove_model = _remove_model


def spark_eviction_capacity(
    session: Session,
    node_id: str,
    now: datetime,
    superseded_applications: Collection[str] = (),
) -> EvictionCapacity:
    """What unused installations on a Spark could free, read-only, and what stays.

    A review asks this to plan the eviction a load needs instead of refusing it:
    the installations the collector can remove (no saved profile points to them
    first, then pointed ones, least recently used first) and a sentence naming
    what it must keep, so a refusal names what blocks. It registers no demand and
    removes nothing. The loads the reviewed one supersedes keep nothing: they
    end when it is accepted, before it waits for the eviction.
    """

    kept_bytes: Counter[str] = Counter()
    items = UnusedStorageCollector._spark_items(
        session,
        node_id,
        _Evidence.read(session, now, superseded_applications),
        Counter(),
        kept_bytes,
    )
    return EvictionCapacity(
        sum(item.freeable for item in items), _kept_sentence(kept_bytes), tuple(items)
    )

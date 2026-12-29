"""Service."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx2
from sqlalchemy.orm import Session, sessionmaker

from vonk_control.categorized_errors import InvalidValue
from vonk_control.lifecycle.model_cache import ModelCacheAdapter, ModelCacheStore
from vonk_control.lifecycle.reconciler import Reconciler
from vonk_control.model_cache.availability import AvailabilityMixin
from vonk_control.model_cache.cancellation import CancellationMixin
from vonk_control.model_cache.catalog import CatalogMixin
from vonk_control.model_cache.checkpoints import CheckpointsMixin, _ProgressWindow
from vonk_control.model_cache.constants import (
    _DEFAULT_MAX_DOWNLOAD_STREAMS,
    _DEFAULT_MAX_PARALLEL_DOWNLOADS,
    _MAX_PARALLEL_DOWNLOADS,
)
from vonk_control.model_cache.contract import CacheOperationKind
from vonk_control.model_cache.core import CoreMixin
from vonk_control.model_cache.download import DownloadMixin
from vonk_control.model_cache.download_admission import DownloadAdmissionMixin
from vonk_control.model_cache.failure import FailureMixin
from vonk_control.model_cache.fleet_removal import FleetRemovalMixin
from vonk_control.model_cache.github import GithubMixin
from vonk_control.model_cache.github_lfs import GithubLfsMixin, _LfsLinks
from vonk_control.model_cache.http import HttpMixin
from vonk_control.model_cache.inventory import InventoryMixin
from vonk_control.model_cache.observation import StorageObserver
from vonk_control.model_cache.operations import OperationsMixin
from vonk_control.model_cache.persistence import (
    _read_operation_payload,
    _store_operation_payload,
)
from vonk_control.model_cache.provider_waits import ProviderWaitsMixin
from vonk_control.model_cache.removal_acceptance import RemovalAcceptanceMixin
from vonk_control.model_cache.removal_execution import RemovalExecutionMixin
from vonk_control.model_cache.removal_reconcile import RemovalReconcileMixin
from vonk_control.model_cache.removal_review import RemovalReviewMixin
from vonk_control.model_cache.removal_scope import RemovalScopeMixin
from vonk_control.model_cache.repair import RepairMixin
from vonk_control.model_cache.resolution import ResolutionMixin
from vonk_control.model_cache.retry import RetryMixin
from vonk_control.model_cache.revisions import RevisionsMixin
from vonk_control.model_cache.scheduler import SchedulerMixin
from vonk_control.model_cache.split_transfer import SplitTransferMixin
from vonk_control.model_cache.storage import StorageMixin
from vonk_control.model_cache.streams import StreamGovernor
from vonk_control.model_cache.transfer import TransferMixin
from vonk_control.model_cache.updates import UpdatesMixin
from vonk_control.model_cache.views import _BackgroundTransfer
from vonk_control.recipe_operations.service import RecipeOperationService
from vonk_control.settings import FREE_SPACE_FOR_COLOCATED_SERVICES_FRACTION
from vonk_control.storage_demands import StorageDemands


@dataclass
class FleetUninstaller:
    """The installation removal owner fleet removal uninstalls through.

    The model cache is built lazily behind its capability guard, so assembly
    cannot set this on the service it gets back (that is the guard's proxy).
    Assembly passes one binding to the cache factory and fills it once the
    recipe lifecycle exists; until then fleet removal retains installations.
    """

    lifecycle: RecipeOperationService | None = None


class ModelCacheService(
    CoreMixin,
    ResolutionMixin,
    RemovalReviewMixin,
    RemovalScopeMixin,
    RemovalAcceptanceMixin,
    FleetRemovalMixin,
    RemovalReconcileMixin,
    RemovalExecutionMixin,
    CatalogMixin,
    DownloadAdmissionMixin,
    TransferMixin,
    SplitTransferMixin,
    DownloadMixin,
    GithubMixin,
    GithubLfsMixin,
    HttpMixin,
    CheckpointsMixin,
    FailureMixin,
    RetryMixin,
    CancellationMixin,
    OperationsMixin,
    SchedulerMixin,
    RepairMixin,
    ProviderWaitsMixin,
    AvailabilityMixin,
    InventoryMixin,
    UpdatesMixin,
    StorageMixin,
    RevisionsMixin,
):
    """Resolve, download, verify, repair and remove NAS model artifacts."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        root: Path | str,
        *,
        free_fraction: object = FREE_SPACE_FOR_COLOCATED_SERVICES_FRACTION,
        max_parallel_downloads: object = _DEFAULT_MAX_PARALLEL_DOWNLOADS,
        max_download_streams: object = _DEFAULT_MAX_DOWNLOAD_STREAMS,
        clock: Callable[[], datetime] | None = None,
        http_client: httpx2.Client | None = None,
        fixture_sources: bool = False,
        trusted_source_hosts: Sequence[str] = ("huggingface.co",),
        huggingface_token_path: Path | None = None,
        runtime_archive_available: Callable[[str, int], bool] | None = None,
        fleet_uninstaller: FleetUninstaller | None = None,
    ) -> None:
        if not isinstance(root, Path):
            root = Path(root)
        if not root.is_absolute() or any(
            part in {"", ".", ".."} for part in root.parts
        ):
            raise InvalidValue("model cache root must be an absolute normalized path")
        if root.is_symlink():
            raise InvalidValue("model cache root must not be a symlink")
        if (
            not isinstance(free_fraction, float | int)
            or isinstance(free_fraction, bool)
            or not 0 <= free_fraction <= 1
        ):
            raise InvalidValue("model cache free fraction must be between 0 and 1")
        if (
            not isinstance(max_parallel_downloads, int)
            or isinstance(max_parallel_downloads, bool)
            or not 1 <= max_parallel_downloads <= _MAX_PARALLEL_DOWNLOADS
        ):
            raise InvalidValue(
                "model cache parallel downloads must be between 1 and 32"
            )
        if (
            not isinstance(max_download_streams, int)
            or isinstance(max_download_streams, bool)
            or not 1 <= max_download_streams <= _MAX_PARALLEL_DOWNLOADS
        ):
            raise InvalidValue("model cache download streams must be between 1 and 32")
        root.mkdir(parents=True, exist_ok=True, mode=0o750)
        for child in (
            "objects",
            "partials",
            "quarantine",
            "manifests",
            "locks",
            "observations",
        ):
            directory = root / child
            if directory.is_symlink():
                raise InvalidValue(
                    "model cache storage directory must not be a symlink"
                )
            directory.mkdir(mode=0o750, exist_ok=True)
        self._fleet_uninstaller = fleet_uninstaller or FleetUninstaller()
        self._sessions = sessions
        self._root = root
        self._free_fraction = float(free_fraction)
        self._storage_demands: StorageDemands | None = None
        self._max_parallel_downloads = max_parallel_downloads
        self._streams = StreamGovernor(max_download_streams)
        self._clock = clock or (lambda: datetime.now(UTC))
        # Rate windows need a monotonic clock; tests replace it like _clock.
        self._monotonic: Callable[[], float] = time.monotonic
        self._removal_gate_after: tuple[str, str] | None = None
        self._removal_request_after: str | None = None
        self._http = http_client
        # Local file and caller-supplied HTTP sources are useful for isolated
        # fixture tests, but are never enabled by the production constructor.
        # Production manifests are resolved from trusted catalog rows only.
        self._fixture_sources = fixture_sources
        self._trusted_source_hosts = frozenset(
            host.strip().lower().rstrip(".")
            for host in trusted_source_hosts
            if host.strip()
        )
        self._huggingface_token_path = (
            Path(huggingface_token_path) if huggingface_token_path is not None else None
        )
        self._runtime_archive_available = runtime_archive_available
        self._lock = threading.RLock()
        self._closed = threading.Event()
        self._revision_scan_at: datetime | None = None
        # Each unbound model digest's last resolved set (None: it did not
        # resolve) and when it is observed again; and each set whose stored
        # manifest did not rebuild, by its row version and next attempt.
        self._model_rechecks: dict[str, tuple[str | None, datetime]] = {}
        self._damaged_manifest_rechecks: dict[str, tuple[datetime, datetime]] = {}
        self._claim_owner = uuid.uuid4().hex
        self._storage_observer = StorageObserver(self)
        self._executor = ThreadPoolExecutor(
            max_workers=max_parallel_downloads,
            thread_name_prefix="vonk-model-cache",
        )
        self._background_operations: dict[str, _BackgroundTransfer] = {}
        # Object digest -> the operation whose transfer in this process writes it.
        self._active_digests: dict[str, str] = {}
        # Provider kind -> when its rate limit or quota wait ends.
        self._provider_cooldowns: dict[str, datetime] = {}
        self._cooldown_lock = threading.Lock()
        # Signed GitHub LFS links, in process memory only.
        self._lfs_links = _LfsLinks()
        self._progress_checkpoints: dict[str, _ProgressWindow] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._range_reserved_bytes = 0
        self._reverified_at: dict[str, datetime] = {}
        # The lifecycle core decides every recovery outcome of an operation; this
        # adapter is the only writer of its stored ``state`` (see the module
        # docstring of ``lifecycle/model_cache.py``).
        self._lifecycle = ModelCacheAdapter(
            self._session,
            clock=lambda: self._clock(),  # noqa: PLW0108 -- tests replace service._clock; read it late
            effects=self,
            read_payload=_read_operation_payload,
            store_payload=lambda operation, payload: _store_operation_payload(
                operation, operation.kind, payload
            ),
            on_end=self._project_end,
        )
        self._reconciler = Reconciler(
            ModelCacheStore(self._session, self._sessions, self._lifecycle, self),
            dict.fromkeys(CacheOperationKind, self._lifecycle),
            clock=lambda: self._clock(),  # noqa: PLW0108 -- tests replace service._clock; read it late
            enabled=True,
        )

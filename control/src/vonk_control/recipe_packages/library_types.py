"""Shared snapshot types for the canonical recipe package reader."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from vonk_forge_contracts import (
    CatalogModelEntry,
    CatalogVocabulary,
    PrebuiltImage,
    PublishedQuickProbe,
    RecipeApi,
    RecipeDisplay,
)
from vonk_forge_contracts.qualification_status import (
    PublishedMeasuredMemory,
    PublishedQualificationStatusView,
)

from vonk_agent_protocol.reason_codes.recipes import RecipePackageCode
from vonk_agent_protocol.wire_model import canonical_message

if TYPE_CHECKING:
    from vonk_control.catalog.revision_contract import PublishedDocument
    from vonk_control.catalog.sync_contract import ManagedCatalogSyncProblem
    from vonk_control.recipe_packages.client import RecipePackageHandle


class RecipeLibraryError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail[:256]
        super().__init__(self.detail)


@dataclass(frozen=True, slots=True)
class RecipeLibrarySourceFile:
    path: str
    blob_sha: str
    size: int


@dataclass(frozen=True, slots=True)
class RecipeLibrarySourceContext:
    path: str
    content_sha256: str
    expected_bytes: int
    files: tuple[RecipeLibrarySourceFile, ...]


@dataclass(frozen=True, slots=True)
class RecipeLibraryRelease:
    version: str
    released_at: str


@dataclass(frozen=True, slots=True)
class RecipeLibraryItem:
    library_commit: str
    source_path: str
    publisher: str
    slug: str
    # ``None`` when the index's display was unreadable: titled by identity.
    display: RecipeDisplay | None
    content_sha256: str
    uri: str
    document: dict[str, object]
    release: RecipeLibraryRelease | None = None
    dependencies: tuple[dict[str, object], ...] = ()
    source_context: RecipeLibrarySourceContext | None = None
    source_bundle: bytes | None = None
    package_handle: RecipePackageHandle | None = None
    package_sha256: str | None = None
    source_bundle_sha256: str | None = None
    # The signed index's CI-built runtime image for this exact revision.
    prebuilt_image: PrebuiltImage | None = None
    # The hardware qualification the signed index derived for this revision.
    qualification: PublishedQualificationStatusView | None = None
    # What each role of this exact content measured on hardware; admission's
    # steady peak. None when the signed index carries none.
    measured_memory: PublishedMeasuredMemory | None = None
    # The current suite's quick probe of this exact content, as the signed index
    # publishes it; informative only. None when the signed index carries none.
    quick_probe: PublishedQuickProbe | None = None
    # The gateway API facts the signed index carries beside this revision, read
    # once at ingress; none when absent or unreadable (the route then publishes
    # no model_info).
    api: RecipeApi | None = None
    # The capabilities this launch serves, as the signed index derived them
    # (the contracts' ``served_capabilities``); none when it carries none.
    served_capabilities: tuple[str, ...] | None = None
    # The creator's display title from the signed index's ``creators`` (the
    # entry's ``creator`` slug resolved once per snapshot); none when it names none.
    creator: str | None = None
    # Blocks this Controller withheld for a word it does not know (``None``
    # above): unknown here, not withdrawn, so a recorded value stays.
    withheld_blocks: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class RecipePackageEntry:
    """One recipe's package as the signed index declares it."""

    publisher: str
    slug: str
    source_path: str
    recipe_content_sha256: str
    package_sha256: str
    size: int
    location: str
    publication_commit: str


@dataclass(frozen=True, slots=True)
class CatalogModel:
    """One index Model as the contract's catalog reader read it.

    ``entry.display`` is ``None`` when this Controller cannot read it: the Model
    stays importable and the stored display stays until a readable one arrives.
    """

    entry: CatalogModelEntry
    #: The document exactly as published: the bytes ``entry.content_sha256``
    #: names, which the reader verified and the import stores unchanged.
    published: PublishedDocument


@dataclass(frozen=True, slots=True)
class RecipeLibraryReadFailure:
    """Why the publisher could not be read while the held library is served.

    ``retry_after_seconds`` is the publisher's own request (rate-limit reset or
    ``Retry-After``); the next check waits at least that long.
    """

    code: RecipePackageCode
    detail: str
    retry_after_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class RecipeLibrarySnapshot:
    commit: str
    items: tuple[RecipeLibraryItem, ...]
    repository: str = "CarstVaartjes/vonk-forge-recipes"
    catalog_entities: tuple[CatalogModel, ...] = ()
    # Index entries the catalog reader skipped, each a sync problem.
    problems: tuple[ManagedCatalogSyncProblem, ...] = ()
    # Entries that need a newer platform: each a note that leaves the sync
    # current, but the view is incomplete, so they pause retraction.
    withheld: tuple[ManagedCatalogSyncProblem, ...] = ()
    # Blocks the catalog reader dropped, words this Controller does not know,
    # and blocks that could not stand without one. A note is reported but is
    # not a skipped entry, does not make the snapshot incomplete and does not
    # pause retraction. A display already stored stays shown until a readable
    # one arrives.
    display_notes: tuple[ManagedCatalogSyncProblem, ...] = ()
    # The library release version (its contract version) and when its
    # recipes last changed.
    version: str | None = None
    updated_at: datetime | None = None
    # The words the release publishes for capabilities and statuses.
    vocabulary: CatalogVocabulary | None = None
    # Set while this snapshot is the held library because the publisher could
    # not be read (or its token was refused) on this tick.
    read_failure: RecipeLibraryReadFailure | None = None


__all__ = [
    "CatalogModel",
    "RecipeLibraryError",
    "RecipeLibraryItem",
    "RecipeLibraryReadFailure",
    "RecipeLibraryRelease",
    "RecipeLibrarySnapshot",
    "RecipeLibrarySourceContext",
    "RecipeLibrarySourceFile",
    "RecipePackageEntry",
]


def _snapshot_content(value: RecipeLibrarySnapshot) -> bytes:
    return canonical_message(
        (
            sorted(
                [
                    (
                        item.uri,
                        item.content_sha256,
                        item.package_sha256,
                        item.source_bundle_sha256,
                        item.prebuilt_image,
                    )
                    for item in value.items
                ],
                key=lambda item: item[0],
            ),
            sorted(model.entry.content_sha256 for model in value.catalog_entities),
        )
    )

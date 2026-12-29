"""The signed catalog's quick probe reaches recipe detail, and only detail.

The quick probe is measured evidence about one exact recipe content, published
beside the revision like qualification: every sync records it for unchanged
revisions too, so a new probe or a withdrawn one reaches the detail without a
new content revision. Lists never carry it; an unreadable newer-suite block is
held back without withdrawing the recorded one.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from vonk_forge_contracts import PublishedQuickProbe

from tests.token_support import TokenCodec
from vonk_control.auth import CursorCodec
from vonk_control.catalog.service import CatalogService
from vonk_control.catalog.sync import ManagedRecipeCatalogSyncService
from vonk_control.catalog.sync_contract import (
    CatalogSyncTrigger,
    ManagedCatalogSyncRequest,
)
from vonk_control.library_projection.service import LibraryProjection
from vonk_control.model_primitives import Base
from vonk_control.recipe_packages.client import RecipePackageClient
from vonk_control.recipe_packages.library_types import RecipeLibrarySnapshot

from .test_catalog_entities import _model, _recipe
from .test_catalog_sync_topology import _item
from .test_recipe_package_transport import _canonical_package_fixture


def _probe(content_sha256: str, *, speed: float = 98.32) -> PublishedQuickProbe:
    """One published probe with its standard choices and one measured variant."""
    standard = {
        "content_sha256": content_sha256,
        "suite": "quick-1",
        "option_choices": {"drafter": "dflash2"},
        "measured_at": "2026-12-11T21:28:36.174553Z",
        "cold_first_request_ms": 1099.1,
        "lanes": [
            {
                "lane": "decode-code",
                "measure": {
                    "kind": "decode",
                    "output_tokens": 512,
                    "reasoning_tokens": 0,
                    "ttft_ms": 204.0,
                    "tokens_per_second": speed,
                    "last_token_ms": 5401.1,
                    "temperature": 0.0,
                },
            },
            {"lane": "needle-32k", "gap": "no-output"},
        ],
    }
    variant_probe = {
        **standard,
        "option_choices": {"drafter": "none"},
        "lanes": [
            {
                "lane": "decode-code",
                "measure": {
                    "kind": "decode",
                    "output_tokens": 512,
                    "ttft_ms": 228.8,
                    "tokens_per_second": speed / 2,
                    "last_token_ms": 10490.5,
                },
            }
        ],
    }
    return PublishedQuickProbe.model_validate(
        {
            "standard": standard,
            "variants": [
                {
                    "non_default_choices": {"drafter": "none"},
                    "probe": variant_probe,
                }
            ],
        }
    )


def test_the_index_parser_carries_the_published_quick_probe_into_the_snapshot(
    tmp_path: Path,
) -> None:
    raw, _row, _package = _canonical_package_fixture()
    index = json.loads(raw)
    entry = index["recipes"][0]
    probe = _probe(entry["content_sha256"])
    entry["quick_probe"] = probe.model_dump(mode="json", exclude_none=True)
    client = RecipePackageClient(cache_root=tmp_path / "packages")
    try:
        snapshot, _packages = client._parse_index(
            json.dumps(index).encode("utf-8"),
            publication_commit=index["source_commit"],
        )
    finally:
        client.close()
    assert snapshot.items[0].quick_probe == probe


def test_sync_carries_the_quick_probe_to_detail_and_withdraws_it() -> None:
    """Catches the probe being dropped, repeated in lists, or withdrawn when withheld."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    catalog = CatalogService(
        sessions, clock=lambda: now, cursors=CursorCodec(b"c" * 32)
    )
    item = replace(_item(_recipe(_model())), dependencies=(_model(),))
    probe = _probe(item.content_sha256)

    class Reader:
        snapshot = RecipeLibrarySnapshot("c" * 40, (item,))

        def list(self):
            return self.snapshot

        def prepare(self, snapshot) -> None:
            return None

        def fetch(self, uri):
            return self.snapshot.items[0]

    reader = Reader()
    sync = ManagedRecipeCatalogSyncService(
        sessions, catalog=catalog, reader=reader, clock=lambda: now
    )

    def shown(
        published: PublishedQuickProbe | None,
        withheld: frozenset[str] = frozenset(),
    ):
        reader.snapshot = RecipeLibrarySnapshot(
            "c" * 40,
            (
                replace(
                    item,
                    quick_probe=published,
                    withheld_blocks=withheld,
                ),
            ),
        )
        sync.sync(
            ManagedCatalogSyncRequest(
                request_key=str(uuid.uuid4()),
                trigger=CatalogSyncTrigger.AUTOMATIC,
                actor="test",
            )
        )
        projection = LibraryProjection(
            sessions, cursors=TokenCodec(b"p" * 32).cursor_codec(), clock=lambda: now
        )
        (listed,) = projection.recipe_library(limit=10).recipes
        return listed, projection.recipe_detail(listed.selector)

    listed, detail = shown(probe)
    # The lists' projected block never repeats the detail-only probe.
    assert listed.projected.quick_probe is None
    assert detail.projected.quick_probe is None
    assert detail.quick_probe == probe
    assert detail.quick_probe is not None
    assert detail.quick_probe.standard is not None
    standard_decode = detail.quick_probe.standard.lanes[0].measure
    assert standard_decode is not None
    assert standard_decode.kind == "decode"
    assert standard_decode.tokens_per_second == 98.32
    assert detail.quick_probe.variants[0].non_default_choices == {"drafter": "none"}
    assert detail.quick_probe.variants[0].probe.suite == "quick-1"

    # A newer suite or lane word this Controller cannot read withholds the block:
    # unknown, not withdrawn, so the recorded probe stays.
    _listed, detail = shown(None, frozenset({"quick_probe"}))
    assert detail.quick_probe == probe

    # A complete automatic view without the block withdraws it.
    _listed, detail = shown(None)
    assert detail.quick_probe is None

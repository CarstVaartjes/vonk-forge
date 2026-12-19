"""The Library facet lists carry every catalog value; a growing catalog never breaks it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from vonk_control.library_projection.service import LibraryProjection

VERSIONS = 600


def test_facets_hold_more_distinct_values_than_any_page() -> None:
    models = [
        SimpleNamespace(
            usage=[f"usage-{index}"],
            family=f"family-{index}",
            line=f"line-{index}",
            version=f"version-{index}",
            quantization=f"quant-{index}",
            identity=SimpleNamespace(publisher=f"publisher-{index}"),
            alignment=[f"alignment-{index}"],
        )
        for index in range(VERSIONS)
    ]

    facets = LibraryProjection._facet_values(cast(Any, models))

    assert len(facets.version) == VERSIONS
    assert len(facets.family) == VERSIONS
    assert len(facets.publisher) == VERSIONS
    assert len(facets.usage) == VERSIONS

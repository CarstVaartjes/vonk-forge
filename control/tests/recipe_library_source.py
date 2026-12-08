from __future__ import annotations

import json
import os
from functools import cache
from pathlib import Path
from typing import Any

import pytest


def recipe_library_root() -> Path:
    configured = os.environ.get("VONK_RECIPE_LIBRARY_ROOT")
    if not configured:
        message = (
            "needs_recipe_library: set VONK_RECIPE_LIBRARY_ROOT to the exact "
            "canonical recipe library checkout"
        )
        if os.environ.get("CI", "").lower() == "true":
            raise RuntimeError(message)
        pytest.skip(message, allow_module_level=True)
    root = Path(configured).resolve()
    index = root / "catalog-index.json"
    if not index.is_file():
        message = (
            "needs_recipe_library: VONK_RECIPE_LIBRARY_ROOT must point to a checkout "
            f"with a built catalog-index.json; run scripts/build-recipe-library {root}"
        )
        if os.environ.get("CI", "").lower() == "true":
            raise FileNotFoundError(message)
        pytest.skip(message, allow_module_level=True)
    return root


@cache
def published_recipe_documents(root: Path) -> dict[str, dict[str, Any]]:
    """Each published Recipe document by slug, from the built catalog index rows.

    The authored ``recipes/*.json`` files are the recipe build's input, in
    whatever authoring form; the index row is the published Recipe. Cached per
    root, so callers must not mutate the documents.
    """

    index = json.loads((root / "catalog-index.json").read_text(encoding="utf-8"))
    documents = (row["document"] for row in index["recipes"])
    return {
        document["identity"]["slug"]: document
        for document in sorted(documents, key=lambda item: item["identity"]["slug"])
    }

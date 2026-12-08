from __future__ import annotations

import importlib.util
import json
import os
from functools import cache
from pathlib import Path
from typing import Any

import pytest

_spec = importlib.util.spec_from_file_location(
    "vonk_check_environment",
    Path(__file__).resolve().parents[2] / "scripts/dev/check_environment.py",
)
assert _spec is not None
assert _spec.loader is not None
_check_environment = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_check_environment)


@cache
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
    if not _check_environment.catalog_is_current(root):
        message = (
            "needs_recipe_library: VONK_RECIPE_LIBRARY_ROOT must point to a checkout "
            "with a built catalog-index.json no older than its recipes/ and models/; "
            f"run scripts/build-recipe-library {root}"
        )
        if os.environ.get("CI", "").lower() == "true":
            raise FileNotFoundError(message)
        pytest.skip(message, allow_module_level=True)
    return root


@cache
def _catalog_index(root: Path) -> dict[str, Any]:
    return json.loads((root / "catalog-index.json").read_text(encoding="utf-8"))


def published_recipe_documents(root: Path) -> dict[str, dict[str, Any]]:
    """Each published Recipe document by slug, from the built catalog index rows.

    The authored ``recipes/*.json`` files are the recipe build's input, in
    whatever authoring form; the index row is the published Recipe. The index
    is cached per root, so callers must not mutate the documents.
    """

    documents = (row["document"] for row in _catalog_index(root)["recipes"])
    return {
        document["identity"]["slug"]: document
        for document in sorted(documents, key=lambda item: item["identity"]["slug"])
    }


def published_model_documents(root: Path) -> dict[str, dict[str, Any]]:
    """Each published Model document by content digest, from the same index."""

    return {
        row["content_sha256"]: row["document"]
        for row in _catalog_index(root)["catalog_entities"]
    }

"""The dev pointer only moves forward along main, whatever the promotion order."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/release/publication/promotion.py"


def _module():
    sys.path.insert(0, str(ROOT / "scripts/release"))
    try:
        loader = importlib.machinery.SourceFileLoader(
            "install_release_publication", str(SCRIPT)
        )
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(ROOT / "scripts/release"))


@pytest.fixture
def ancestry():
    older = "1" * 40
    newer = "2" * 40
    statuses = {(older, newer): 0, (newer, older): 1}

    def status(current: str, next_source: str) -> int:
        return statuses.get((current, next_source), 128)

    return _module(), status, older, newer


def test_dev_pointer_advances_to_a_descendant_or_the_same_source(ancestry) -> None:
    module, status, older, newer = ancestry
    module._require_dev_descendant(older, newer, ancestry=status)
    module._require_dev_descendant(newer, newer, ancestry=status)


def test_dev_pointer_refuses_an_older_source(ancestry) -> None:
    module, status, older, newer = ancestry
    with pytest.raises(module.PublicationError):
        module._require_dev_descendant(newer, older, ancestry=status)
    module._require_dev_descendant(older, newer, ancestry=status)
    module._require_dev_descendant(newer, newer, ancestry=status)


def test_dev_pointer_refuses_unknown_ancestry(ancestry) -> None:
    module, status, _older, newer = ancestry
    with pytest.raises(module.PublicationError):
        module._require_dev_descendant("0" * 40, newer, ancestry=status)

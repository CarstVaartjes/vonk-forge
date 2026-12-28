"""Every non-test reader of ``catalog-index.json`` must go through ``read_catalog``.

Kept because hand-parsed ``catalog-index.json`` readers silently drift when the
catalog contract changes (#3260).
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SCAN_ROOTS = ("control/src", "scripts")
_TARGET = "catalog-index.json"


def _is_python_source(path: Path) -> bool:
    if path.suffix == ".py":
        return True
    if path.suffix == "":
        try:
            first_line = path.read_text(encoding="utf-8").splitlines()[:1]
        except OSError, UnicodeDecodeError:
            return False
        return bool(first_line and "python" in first_line[0])
    return False


def unguarded_catalog_index_readers(source: str) -> bool:
    """True when Python source parses ``catalog-index.json`` without ``read_catalog``."""
    if "read_catalog(" in source:
        return False
    return any(
        _TARGET in line and ("json.loads(" in line or "_load_json(" in line)
        for line in source.splitlines()
    )


def test_every_catalog_index_reader_uses_read_catalog() -> None:
    offenders: list[str] = []
    for rel_root in _SCAN_ROOTS:
        base = ROOT / rel_root
        for path in sorted(base.rglob("*")):
            if not path.is_file() or not _is_python_source(path):
                continue
            text = path.read_text(encoding="utf-8")
            if unguarded_catalog_index_readers(text):
                offenders.append(path.relative_to(ROOT).as_posix())
    assert offenders == [], (
        "Read catalog-index.json through vonk_forge_contracts.read_catalog "
        f"instead of raw JSON parsing: {offenders}"
    )


def test_catalog_index_reader_guard_catches_raw_json_readers() -> None:
    bad = 'index = json.loads((root / "catalog-index.json").read_text())\n'
    good = (
        'index = read_catalog(json.loads((root / "catalog-index.json").read_text()))\n'
    )
    assert unguarded_catalog_index_readers(bad) is True
    assert unguarded_catalog_index_readers(good) is False

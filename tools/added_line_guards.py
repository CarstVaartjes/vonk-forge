#!/usr/bin/env python3
"""Refuse a diff that newly adds ``exclude_none=True`` under ``control/src``.

A document dumped without its ``None`` values and later validated back through
a contract with a nullable-but-required field fails with "Field required".
Store and re-read dumps keep their nulls. An output-only dump (an API view, a
hash input, a third party's document) carries ``# output-only`` on the same
line, stating that nothing reads it back. Only added lines are checked, so the
pre-existing sites are untouched.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.patch_lines import (  # noqa: E402 -- the repository imports follow the repository root's sys.path entry
    added_lines,
)

SCOPE = "control/src/"
FORBIDDEN = "exclude_none=True"
MARKER = "# output-only"


def violations(patch: str, root: Path = ROOT) -> list[str]:
    """``path:line`` of each added line that drops nulls without the marker."""
    found = []
    for path, numbers in added_lines(patch).items():
        file = root / path
        if not path.startswith(SCOPE) or not numbers or not file.is_file():
            continue
        lines = file.read_text(encoding="utf-8").splitlines()
        for number in sorted(numbers):
            text = lines[number - 1]
            if FORBIDDEN in text and MARKER not in text:
                found.append(f"{path}:{number}")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("patch", help="unified diff file")
    found = violations(Path(parser.parse_args().patch).read_text(encoding="utf-8"))
    for site in found:
        print(
            f"{site}: exclude_none=True drops the nulls a contract may require;"
            f" keep them, or mark an output-only dump with '{MARKER}'",
            file=sys.stderr,
        )
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())

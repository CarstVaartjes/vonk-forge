#!/usr/bin/env python3
"""The protocol project's metadata owns its wheel identity.

Run directly, it prints the protocol wheel filename.
"""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path


def protocol_wheel_name(root: Path) -> str:
    project = tomllib.loads(
        (root / "agent_protocol/pyproject.toml").read_text(encoding="utf-8")
    )["project"]
    return f"vonk_agent_protocol-{project['version']}-py3-none-any.whl"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Print the protocol wheel filename from the canonical project metadata."
    )
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[2]
    )
    print(protocol_wheel_name(parser.parse_args().root))

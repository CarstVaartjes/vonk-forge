"""Refuse a Controller message that the last stable Spark agent would refuse.

The agent refuses unknown members and words, and a stable Controller serves the
agents of the previous stable release until each is upgraded. This compares
every response the ``/agent/`` routes may send (claims with their plans, grants,
assignments, verdicts) under the current wire schema with the wire schema of
the published stable release, and exits 1 for a shape its agent refuses. A
field in ``AGENT_FIELD_SINCE`` with a later release than that stable one is
left out first: the Controller never sends it to that agent.

    python tools/agent_compatibility_report.py

The stable schema is read at the commit the signed release names. As in
``client_compatibility_report``, whose comparison and limits this shares, a
signature that does not verify fails closed and an outage is a ``::warning::``.
A release commit without the schema at this path fails: the file moved.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from cluster_profiles.cli_update import (
    _NOTICE_ORIGIN,
    INSTALLER_PUBLIC_KEY,
    CliUpdateError,
    CliUpdateIngressError,
    _download,
    _signed_release,
    open_https,
)
from tools.client_compatibility_report import breaks
from vonk_control.agent_field_versions import AGENT_FIELD_SINCE, Version, parse_version
from vonk_control.contract_graph import schema_application

_WIRE_SCHEMA = "rust/crates/vonk-agent-protocol/schema/wire.json"
_SOURCE = "https://raw.githubusercontent.com/CarstVaartjes/vonk-forge"
_MAX_SCHEMA_BYTES = 16 * 1024 * 1024
_ROOT = Path(__file__).resolve().parents[1]


def agent_breaks(
    paths: dict[str, Any],
    stable: dict[str, Any],
    current: dict[str, Any],
    stable_version: Version,
) -> list[str]:
    """Every shape the ``/agent/`` responses of ``paths`` may send that the
    agent of ``stable_version`` refuses; the schemas are ``wire.json`` documents."""

    def document(wire: dict[str, Any]) -> dict[str, Any]:
        text = json.dumps({"paths": agent_paths, "schemas": wire["$defs"]})
        moved = json.loads(text.replace("#/$defs/", "#/components/schemas/"))
        return {
            "paths": moved["paths"],
            "components": {"schemas": moved["schemas"]},
        }

    agent_paths = {
        path: item for path, item in paths.items() if path.startswith("/agent/")
    }
    prior, candidate = document(stable), document(current)
    for (model, field), since in AGENT_FIELD_SINCE.items():
        if stable_version < since:
            schema = candidate["components"]["schemas"][model.__name__]
            del schema["properties"][field]
    return breaks(prior, candidate)


def _stable_schema(source_sha: object) -> dict[str, Any]:
    """The wire schema at the release commit; an absent file ends the run."""
    url = f"{_SOURCE}/{source_sha}/{_WIRE_SCHEMA}"
    try:
        return json.loads(_download(url, _MAX_SCHEMA_BYTES))
    except CliUpdateIngressError:
        raise
    except CliUpdateError:
        # The download reads a 404 as "not published yet", but a commit's files
        # are fixed: ask once more what the answer is.
        try:
            with open_https(urllib.request.Request(url), timeout=20):
                pass
        except urllib.error.HTTPError as answer:
            answer.close()
            if answer.code == 404:
                raise SystemExit(
                    f"stable release commit {source_sha} has no {_WIRE_SCHEMA}: "
                    "read its schema at the path it had there"
                ) from None
        except OSError:
            pass
        raise


def main() -> int:
    try:
        release, _base = _signed_release(
            channel="stable",
            public_key=INSTALLER_PUBLIC_KEY,
            origin=_NOTICE_ORIGIN,
            download=_download,
        )
        version = str(release["version"])
        stable = _stable_schema(release["source_sha"])
    except CliUpdateIngressError:
        raise
    except CliUpdateError as error:
        print(f"::warning::stable agent contract unavailable: {error}")
        return 0
    found = agent_breaks(
        schema_application().openapi()["paths"],
        stable,
        json.loads((_ROOT / _WIRE_SCHEMA).read_text()),
        parse_version(version),
    )
    print(f"## The stable {version} agent against this Controller's messages\n")
    if not found:
        print("No message it would refuse.")
        return 0
    print(
        f"{len(found)} message shape(s) it would refuse. Send a new field only to "
        "an agent that reads it (`vonk_control/agent_field_versions.py`):\n"
    )
    print("\n".join(f"- {item}" for item in found))
    return 1


if __name__ == "__main__":
    sys.exit(main())

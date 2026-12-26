"""The report names a message the last stable agent would refuse."""

from __future__ import annotations

import copy
import urllib.error
from typing import Any

import pytest

from cluster_profiles import cli_update
from tools import agent_compatibility_report
from tools.agent_compatibility_report import agent_breaks, main

_PATHS = {
    "/agent/claim": {
        "post": {
            "responses": {
                "200": {
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/AgentClaim"}
                        }
                    }
                }
            }
        }
    }
}


def _object(**properties: object) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "properties": properties}


_STABLE = {
    "$defs": {
        "AgentClaim": _object(
            operation={"type": "string", "enum": ["recipe.start"]},
            placement={"$ref": "#/$defs/CompiledPlacement"},
        ),
        "CompiledPlacement": _object(rank={"type": "integer"}),
        "ClaimRequest": _object(hostname={"type": "string"}),
    }
}


def _current() -> dict[str, Any]:
    wire = copy.deepcopy(_STABLE)
    wire["$defs"]["CompiledPlacement"]["properties"]["working_disk_bytes"] = {
        "type": "integer"
    }
    return wire


def test_a_field_withheld_from_the_stable_agent_is_no_break() -> None:
    assert agent_breaks(_PATHS, _STABLE, _current(), (1, 2, 1)) == []
    # An agent of the release the field is declared for gets it, so it must read it.
    (found,) = agent_breaks(_PATHS, _STABLE, _current(), (1, 2, 2))
    assert "'working_disk_bytes'" in found


def test_any_other_new_field_or_word_a_controller_sends_is_a_break() -> None:
    current = _current()
    current["$defs"]["CompiledPlacement"]["properties"]["zone"] = {"type": "string"}
    current["$defs"]["AgentClaim"]["properties"]["operation"]["enum"].append("new")
    # What the agent sends may grow: the Controller of the same release reads it.
    current["$defs"]["ClaimRequest"]["properties"]["extra"] = {"type": "string"}

    word, field = agent_breaks(_PATHS, _STABLE, current, (1, 2, 1))
    assert "'new'" in word
    assert "'zone'" in field


def test_a_moved_schema_fails_and_an_outage_only_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status = 404

    def answer(request: Any, *, timeout: float) -> object:
        raise urllib.error.HTTPError(request.full_url, status, "", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(
        agent_compatibility_report,
        "_signed_release",
        lambda **_: ({"version": "1.2.1", "source_sha": "a" * 40}, ""),
    )
    monkeypatch.setattr(cli_update, "open_https", answer)
    monkeypatch.setattr(agent_compatibility_report, "open_https", answer)
    monkeypatch.setattr(cli_update.time, "sleep", lambda _: None)

    with pytest.raises(SystemExit) as ended:
        main()
    assert ended.value.code

    status = 503
    assert main() == 0

"""The report names a message the last stable agent would refuse."""

from __future__ import annotations

import copy
from typing import Any

from tools.agent_compatibility_report import agent_breaks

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
_WORKING_DISK = "POST /agent/claim 200.placement: new property 'working_disk_bytes'"


def _current() -> dict[str, Any]:
    wire = copy.deepcopy(_STABLE)
    wire["$defs"]["CompiledPlacement"]["properties"]["working_disk_bytes"] = {
        "type": "integer"
    }
    return wire


def test_a_field_withheld_from_the_stable_agent_is_no_break() -> None:
    assert agent_breaks(_PATHS, _STABLE, _current(), (1, 2, 1)) == []
    # An agent of the release the field is declared for gets it, so it must read it.
    assert agent_breaks(_PATHS, _STABLE, _current(), (1, 2, 2)) == [_WORKING_DISK]


def test_any_other_new_field_or_word_a_controller_sends_is_a_break() -> None:
    current = _current()
    current["$defs"]["CompiledPlacement"]["properties"]["zone"] = {"type": "string"}
    current["$defs"]["AgentClaim"]["properties"]["operation"]["enum"].append("new")
    # What the agent sends may grow: the Controller of the same release reads it.
    current["$defs"]["ClaimRequest"]["properties"]["extra"] = {"type": "string"}

    assert agent_breaks(_PATHS, _STABLE, current, (1, 2, 1)) == [
        "POST /agent/claim 200.operation: may now be ['new']",
        "POST /agent/claim 200.placement: new property 'zone'",
    ]

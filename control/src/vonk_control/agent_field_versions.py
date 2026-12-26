"""Which fields of a Controller message the agent of one Spark can read.

The agent refuses unknown members, so a Spark on the previous stable release
would refuse every message that carries a field its release does not know. The
producer of such a field asks ``agent_reads`` while it builds the document and
leaves the field out for that Spark: the order, its manifest and its digests
then all bind the one document the Spark gets.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from pydantic import BaseModel
from sqlalchemy.orm import Session

from vonk_agent_protocol.compiled_execution_plan import CompiledPlacement
from vonk_agent_protocol.outcome import UnknownOutcomeError
from vonk_control.inventory.items import runtime_value
from vonk_control.models.fleet import AgentNode

type Version = tuple[int, int, int]

#: The first release whose agent reads the field. CI's agent compatibility
#: report refuses a field the last stable agent does not know unless it is here
#: with a later release. Delete an entry, and its ``agent_reads`` call, once the
#: previous stable minor reads the field too.
AGENT_FIELD_SINCE: Final[Mapping[tuple[type[BaseModel], str], Version]] = {
    (CompiledPlacement, "working_disk_bytes"): (1, 2, 2),
}


def parse_version(value: str) -> Version:
    """The release of ``1.2.2`` or of a development build ``1.2.2~dev.N``."""
    major, minor, patch = value.split("~", 1)[0].split(".")
    return int(major), int(minor), int(patch)


def agent_reads(
    session: Session, node_id: str, model: type[BaseModel], field: str
) -> bool:
    """Whether the agent this Spark last reported reads ``field`` of ``model``.

    An unknown or unreadable identity reads only what every agent reads.
    """
    since = AGENT_FIELD_SINCE[model, field]
    try:
        version = runtime_value(
            session.get(AgentNode, node_id), lambda identity: identity.semantic_version
        )
    except UnknownOutcomeError:
        return False
    return version is not None and parse_version(version) >= since

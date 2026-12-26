"""The free disk a Spark can offer a claim.

A Spark's agent removes its unused model objects (model files no
installation links or names and no live operation protects), least recently
used first, before a claim writes (``store_retention::make_room``). Admission
and the storage collector therefore count them as space the Spark frees
itself: an installation is uninstalled, or work refused, only for a need
beyond free plus those bytes. An agent that does not report them (older) is
judged on free alone.

The agent never removes a claim's own objects, so a claim cannot count those
of them the unused bytes include. Each object of the agent's store scan says
whether the same report's unused bytes count it; one that does not say (an
older agent), and reused bytes whose files are unknown, count as included.

An installation's compile cache keeps what its engine converted or compiled
before. The next load of that installation reuses it, so its working space
already holds those bytes (``cached_working_bytes``).
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from vonk_agent_protocol.inventory import ModelStoreObject
from vonk_agent_protocol.state_machines import InstallationState
from vonk_control.inventory.repository import newest_snapshot_ids
from vonk_control.models.execution import InstallationNode, RecipeInstallation
from vonk_control.models.telemetry import NodeInventorySnapshot


def spark_free_bytes(
    free: int,
    unused_model_bytes: int | None,
    *,
    own: Iterable[ModelStoreObject] = (),
    own_unknown_bytes: int = 0,
) -> int:
    """``free`` plus the Spark's unused model bytes, less those of the claim's
    own files (``own``, as the agent's store scan reports them) the unused
    bytes count. A file that does not say, and ``own_unknown_bytes`` (reused
    bytes whose files the scan cannot describe), count as counted."""

    counted = own_unknown_bytes + sum(
        item.bytes for item in own if item.unused is not False
    )
    # Only bytes that do not say can count more than the unused bytes.
    return free + max(0, (unused_model_bytes or 0) - counted)


def cached_working_bytes(
    session: Session, node_id: str, recipe_revision_id: str
) -> int:
    """What the recipe's installation on the Spark already holds in its compile
    cache, by the newest inventory; 0 when the agent reports none (an older
    agent) or nothing of the recipe is installed there.

    Installations of one recipe differ in their options, and only one of them is
    loaded: the smallest cache counts.
    """

    caches = session.scalar(
        select(NodeInventorySnapshot.compile_caches).where(
            NodeInventorySnapshot.id.in_(newest_snapshot_ids((node_id,)))
        )
    )
    if not isinstance(caches, list):
        return 0
    held = {item.installation_id: item.bytes for item in caches}
    return min(
        (
            held.get(installation_id, 0)
            for installation_id in session.scalars(
                select(InstallationNode.installation_id)
                .join(
                    RecipeInstallation,
                    RecipeInstallation.id == InstallationNode.installation_id,
                )
                .where(
                    InstallationNode.node_id == node_id,
                    RecipeInstallation.recipe_revision_id == recipe_revision_id,
                    RecipeInstallation.state == InstallationState.INSTALLED,
                )
            )
        ),
        default=0,
    )

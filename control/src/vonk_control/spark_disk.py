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
older agent) counts as included.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping

from vonk_agent_protocol.inventory import ModelStoreObject


def spark_free_bytes(
    free: int,
    unused_model_bytes: int | None,
    *,
    store: Mapping[str, ModelStoreObject] | None = None,
    kept: Collection[str] | None = (),
) -> int:
    """``free`` plus the Spark's unused model bytes, less those of the objects
    named in ``kept`` (the claim's own files) that ``store`` (the agent's
    store scan, by digest) says the unused bytes count. Without the scan or
    the claim's files (``kept`` None), any unused byte may be the claim's own:
    none count."""

    if kept is None or (kept and store is None):
        return free
    counted = sum(
        item.bytes
        for digest in kept
        if (item := (store or {}).get(digest)) is not None and item.unused is not False
    )
    # Only objects of unknown standing can count more than the unused bytes.
    return free + max(0, (unused_model_bytes or 0) - counted)

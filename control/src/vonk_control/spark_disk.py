"""The free disk a Spark can offer a claim.

A Spark's agent removes its unused model objects (model files no
installation links or names and no live operation protects), least recently
used first, before a claim writes (``store_retention::make_room``), and its
helper removes unmounted compile-cache directories under space pressure.
Admission and the storage collector therefore count both as space the Spark
frees itself: an installation is uninstalled, or work refused, only for a
need beyond free plus those bytes. An agent that does not report them (older)
is judged on free alone.

The agent never removes a claim's own objects, so a claim cannot count those
of them the unused bytes include. Each object of the agent's store scan says
whether the same report's unused bytes count it; one that does not say (an
older agent), and reused bytes whose files are unknown, count as included.
"""

from __future__ import annotations

from collections.abc import Iterable

from vonk_agent_protocol.inventory import ModelStoreObject


def spark_free_bytes(
    free: int,
    unused_model_bytes: int | None,
    unused_compile_cache_bytes: int | None = None,
    *,
    own: Iterable[ModelStoreObject] = (),
    own_unknown_bytes: int = 0,
) -> int:
    """``free`` plus the Spark's unused model bytes, less those of the claim's
    own files (``own``, as the agent's store scan reports them) the unused
    bytes count, plus its freeable compile-cache bytes. A file that does not
    say, and ``own_unknown_bytes`` (reused bytes whose files the scan cannot
    describe), count as counted."""

    counted = own_unknown_bytes + sum(
        item.bytes for item in own if item.unused is not False
    )
    # Only bytes that do not say can count more than the unused bytes.
    return (
        free
        + max(0, (unused_model_bytes or 0) - counted)
        + max(0, unused_compile_cache_bytes or 0)
    )

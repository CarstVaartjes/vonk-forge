"""Admission judges a Spark's disk as free plus what its agent frees itself.

A Spark's agent removes its unused model files before a claim writes, so
every admission decision counts them (``spark_free_bytes``). A decision that
read the raw free disk would refuse work the Spark can take, while the
storage collector, counting them, removes nothing for it: the work would
wait for ever.
"""

from __future__ import annotations

from vonk_agent_protocol.inventory import ModelStoreObject
from vonk_control.spark_disk import spark_free_bytes


def test_free_disk_counts_unused_model_files_less_the_claims_own_counted_ones() -> None:
    assert spark_free_bytes(100, None) == 100
    assert spark_free_bytes(100, 50) == 150

    def own(unused: bool | None) -> list[ModelStoreObject]:
        return [ModelStoreObject(sha256="a" * 64, bytes=20, unused=unused)]

    # The agent never removes a claim's own objects: those its unused bytes
    # count are taken off; protected or linked ones were never in them.
    assert spark_free_bytes(100, 50, own=own(True)) == 130
    assert spark_free_bytes(100, 50, own=own(False)) == 150
    # A file that does not say (an older agent) may be among them.
    assert spark_free_bytes(100, 50, own=own(None)) == 130
    assert spark_free_bytes(100, 10, own=own(None)) == 100
    # Reused bytes whose files are unknown are all taken off.
    assert spark_free_bytes(100, 50, own_unknown_bytes=20) == 130
    assert spark_free_bytes(100, 10, own_unknown_bytes=20) == 100
    # Freeable compile caches are added on top, independent of model claims.
    assert spark_free_bytes(100, 50, 30) == 180
    assert spark_free_bytes(100, None, 30) == 130
    assert spark_free_bytes(100, 50, None) == 150
    assert spark_free_bytes(100, 50, 30, own=own(True)) == 160
    assert spark_free_bytes(100, 50, 30, own_unknown_bytes=50) == 130

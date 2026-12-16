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

OWN, OTHER = "a" * 64, "b" * 64


def test_free_disk_counts_unused_model_files_less_the_claims_own_counted_ones() -> None:
    assert spark_free_bytes(100, None) == 100
    assert spark_free_bytes(100, 50) == 150

    def store(unused: bool | None) -> dict[str, ModelStoreObject]:
        return {OWN: ModelStoreObject(sha256=OWN, bytes=20, unused=unused)}

    # The agent never removes a claim's own objects: those its unused bytes
    # count are taken off; protected or linked ones were never in them.
    assert spark_free_bytes(100, 50, store=store(True), kept={OWN}) == 130
    assert spark_free_bytes(100, 50, store=store(False), kept={OWN}) == 150
    # An older agent does not say: its bytes may include the claim's own.
    assert spark_free_bytes(100, 50, store=store(None), kept={OWN}) == 130
    assert spark_free_bytes(100, 10, store=store(None), kept={OWN}) == 100
    # A claim file the scan does not hold is not among the unused bytes.
    assert spark_free_bytes(100, 50, store=store(True), kept={OTHER}) == 150
    # Without the scan or the claim's files, any unused byte may be its own.
    assert spark_free_bytes(100, 50, store=None, kept={OWN}) == 100
    assert spark_free_bytes(100, 50, store=store(False), kept=None) == 100

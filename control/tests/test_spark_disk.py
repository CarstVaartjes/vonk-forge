"""Admission judges a Spark's disk as free plus what its agent frees itself.

A Spark's agent removes its unused model files before a claim writes, so
every admission decision counts them (``spark_free_bytes``). A decision that
read the raw free disk would refuse work the Spark can take, while the
storage collector, counting them, removes nothing for it: the work would
wait for ever.
"""

from __future__ import annotations

from vonk_control.spark_disk import spark_free_bytes


def test_free_disk_counts_unused_model_files_less_what_the_claim_reuses() -> None:
    assert spark_free_bytes(100, None) == 100
    assert spark_free_bytes(100, 50) == 150
    # The agent never removes a claim's own objects.
    assert spark_free_bytes(100, 50, reused_model_bytes=20) == 130
    assert spark_free_bytes(100, 50, reused_model_bytes=80) == 100

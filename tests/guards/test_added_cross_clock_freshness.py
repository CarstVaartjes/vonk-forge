"""Added-line guard refuses new cross-clock freshness comparisons."""

from __future__ import annotations

from pathlib import Path

from tools.added_line_guards import cross_clock_freshness


def test_cross_clock_freshness_flags_agent_observed_at_vs_controller_time(
    tmp_path: Path,
) -> None:
    module = tmp_path / "control/src/vonk_control/example.py"
    module.parent.mkdir(parents=True)
    module.write_text(
        "# updated_at >= observed_at in comment is ignored\n"
        "stale = row.updated_at >= observed_at\n"
        "ok = row.updated_at >= received_at\n",
        encoding="utf-8",
    )
    patch = (
        "diff --git a/control/src/vonk_control/example.py b/control/src/vonk_control/example.py\n"
        "--- /dev/null\n"
        "+++ b/control/src/vonk_control/example.py\n"
        "@@ -0,0 +1,3 @@\n"
        "+# updated_at >= observed_at in comment is ignored\n"
        "+stale = row.updated_at >= observed_at\n"
        "+ok = row.updated_at >= received_at\n"
    )
    assert cross_clock_freshness(patch, root=tmp_path) == [
        "control/src/vonk_control/example.py:2"
    ]

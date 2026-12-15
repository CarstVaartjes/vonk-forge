"""A newly added ``exclude_none=True`` needs the output-only marker."""

from pathlib import Path

from tools.added_line_guards import violations

_PATCH = """\
diff --git a/control/src/vonk_control/x.py b/control/src/vonk_control/x.py
--- a/control/src/vonk_control/x.py
+++ b/control/src/vonk_control/x.py
@@ -1,0 +2,2 @@
+    stored = model.model_dump(mode="json", exclude_none=True)
+    view = model.model_dump(exclude_none=True)  # output-only
"""


def test_only_the_unmarked_added_dump_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "control/src/vonk_control/x.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        "def f(model):\n"
        '    stored = model.model_dump(mode="json", exclude_none=True)\n'
        "    view = model.model_dump(exclude_none=True)  # output-only\n"
    )
    assert violations(_PATCH, tmp_path) == ["control/src/vonk_control/x.py:2"]

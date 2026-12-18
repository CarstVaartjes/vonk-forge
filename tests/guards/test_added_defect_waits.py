"""A newly added handler must not turn a TypeError/KeyError into a wait."""

from pathlib import Path

from tools.added_line_guards import defect_waits

_SOURCE = """\
def f(g, is_definite):
    try:
        g()
    except (TypeError, ValueError) as error:
        raise RunSwitchRetryLater("x") from error
    try:
        g()
    except KeyError as error:
        if is_definite(error):
            raise
        return None
    try:
        g()
    except KeyError:
        return None
    try:
        g()
    except KeyError:  # transient-ok
        return None
"""
_PATCH = """\
diff --git a/control/src/vonk_control/x.py b/control/src/vonk_control/x.py
--- a/control/src/vonk_control/x.py
+++ b/control/src/vonk_control/x.py
@@ -1,0 +1,18 @@
"""


def test_only_the_unclassified_added_handlers_are_refused(tmp_path: Path) -> None:
    source = tmp_path / "control/src/vonk_control/x.py"
    source.parent.mkdir(parents=True)
    source.write_text(_SOURCE)
    patch = _PATCH + "".join(f"+{line}\n" for line in _SOURCE.splitlines())
    assert defect_waits(patch, tmp_path) == [
        "control/src/vonk_control/x.py:4",
        "control/src/vonk_control/x.py:14",
    ]

"""A newly added raw ``json.loads`` outside ``strict_json.py`` is refused."""

from pathlib import Path

from tools.added_line_guards import raw_json_loads

_PATCH = """\
diff --git a/control/src/vonk_control/example.py b/control/src/vonk_control/example.py
--- a/control/src/vonk_control/example.py
+++ b/control/src/vonk_control/example.py
@@ -1,0 +5,4 @@
+    a = json.loads(raw)
+    b = j.loads(raw)
+    c = parse_json(raw)
+    d = strict.loads(raw)
diff --git a/control/src/vonk_control/strict_json.py b/control/src/vonk_control/strict_json.py
--- a/control/src/vonk_control/strict_json.py
+++ b/control/src/vonk_control/strict_json.py
@@ -1,0 +2,1 @@
+    return json.loads(raw)
"""


def test_only_added_raw_json_loads_outside_strict_json_are_refused(
    tmp_path: Path,
) -> None:
    example = tmp_path / "control/src/vonk_control/example.py"
    example.parent.mkdir(parents=True)
    example.write_text(
        "import json\n"
        "import json as j\n"
        "from json import loads as parse_json\n"
        "def f(raw, strict):\n"
        "    a = json.loads(raw)\n"
        "    b = j.loads(raw)\n"
        "    c = parse_json(raw)\n"
        "    d = strict.loads(raw)\n"
        "    return a, b, c, d\n"
    )
    owner = tmp_path / "control/src/vonk_control/strict_json.py"
    owner.write_text("import json\ndef parse(raw):\n    return json.loads(raw)\n")
    assert raw_json_loads(_PATCH, tmp_path) == [
        "control/src/vonk_control/example.py:5",
        "control/src/vonk_control/example.py:6",
        "control/src/vonk_control/example.py:7",
    ]

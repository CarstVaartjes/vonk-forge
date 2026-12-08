"""The added line numbers of each file in a unified diff, read from the diff alone."""

from __future__ import annotations

import re

_HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def added_lines(patch: str) -> dict[str, set[int]]:
    """Each file the patch leaves in the tree, with the new-side numbers of its added lines.

    A file that the patch only shortens is present with no lines; a deleted
    file (``+++ /dev/null``) is absent.
    """
    files: dict[str, set[int]] = {}
    path = ""
    line = 0
    in_hunk = False
    for text in patch.splitlines():
        if text.startswith("diff --git "):
            in_hunk = False
        elif text.startswith("+++ ") and not in_hunk:
            path = text[6:] if text.startswith("+++ b/") else ""
            if path:
                files.setdefault(path, set())
        elif match := _HUNK.match(text):
            line = int(match.group(1))
            in_hunk = True
        elif in_hunk and path and text.startswith("+"):
            files[path].add(line)
            line += 1
        elif in_hunk and text.startswith(" "):
            line += 1
    return files

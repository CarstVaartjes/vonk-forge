"""Added-line guard refuses new ``git`` subprocess calls in test files."""

from __future__ import annotations

from pathlib import Path

from tools.added_line_guards import git_in_tests


def test_git_in_tests_flags_new_subprocess_git_and_allows_comments(
    tmp_path: Path,
) -> None:
    test_file = tmp_path / "tests/test_example.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text(
        "import subprocess\n"
        "# git init is forbidden in tests\n"
        'subprocess.run(["git", "init", "-q"], check=True)\n'
        "value = 1\n",
        encoding="utf-8",
    )
    patch = (
        "diff --git a/tests/test_example.py b/tests/test_example.py\n"
        "--- /dev/null\n"
        "+++ b/tests/test_example.py\n"
        "@@ -0,0 +1,4 @@\n"
        "+import subprocess\n"
        "+# git init is forbidden in tests\n"
        '+subprocess.run(["git", "init", "-q"], check=True)\n'
        "+value = 1\n"
    )
    assert git_in_tests(patch, root=tmp_path) == ["tests/test_example.py:3"]

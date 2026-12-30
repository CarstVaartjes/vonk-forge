"""Added-line guard refuses new SQL locks outside approved L12 categories."""

from __future__ import annotations

from pathlib import Path

from tools.added_line_guards import new_sql_locks


def _patch(rel: str, added: list[str]) -> str:
    body = "\n".join(f"+{line}" for line in added)
    return (
        f"diff --git a/{rel} b/{rel}\n"
        "--- /dev/null\n"
        f"+++ b/{rel}\n"
        f"@@ -0,0 +1,{len(added)} @@\n"
        f"{body}\n"
    )


def test_new_sql_locks_flags_unapproved_locks_and_allows_approved_categories(
    tmp_path: Path,
) -> None:
    bad_rel = "control/src/vonk_control/example.py"
    bad_lines = [
        '"""with_for_update in module docstring is ignored."""',
        "# SELECT 1 FOR UPDATE in comment is ignored",
        "row = s.scalar(select(Foo).with_for_update())",
        "claim = s.scalar(select(Foo).with_for_update(skip_locked=True))",
        "s.execute(text('SELECT 1 FROM foo FOR UPDATE'))",
        "s.execute(text('LOCK TABLE foo IN ACCESS SHARE MODE'))",
        "s.execute(text('SELECT pg_try_advisory_xact_lock(1)'))",
    ]
    bad_file = tmp_path / bad_rel
    bad_file.parent.mkdir(parents=True)
    bad_file.write_text("\n".join(bad_lines) + "\n", encoding="utf-8")

    assert new_sql_locks(_patch(bad_rel, bad_lines), root=tmp_path) == [
        f"{bad_rel}:3",
        f"{bad_rel}:5",
        f"{bad_rel}:6",
        f"{bad_rel}:7",
    ]

    for allowed_rel in (
        "control/src/vonk_control/db/startup.py",
        "control/src/vonk_control/exact_integer_adoption.py",
        "control/src/vonk_control/enrollment/service.py",
        "control/src/vonk_control/security/browser_auth.py",
        "control/src/vonk_control/pki/local_ca.py",
    ):
        allowed_lines = ["row = s.scalar(select(Foo).with_for_update())"]
        target = tmp_path / allowed_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(allowed_lines) + "\n", encoding="utf-8")
        assert new_sql_locks(_patch(allowed_rel, allowed_lines), root=tmp_path) == []

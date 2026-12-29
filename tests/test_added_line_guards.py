"""New inline 64-hex digest patterns belong in the shared identifiers."""

from pathlib import Path

from tools.added_line_guards import inline_digest_patterns


def _write(root: Path, path: str, lines: list[str]) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_only_new_inline_digest_literals_outside_owners_are_refused(
    tmp_path: Path,
) -> None:
    python = "control/src/vonk_control/x.py"
    _write(
        tmp_path,
        python,
        [
            'existing = r"^[0-9a-f]{64}$"',
            'digest = r"^[0-9a-f]{64}$"',
            'prefixed = r"^sha256:[a-f0-9]{64}$"',
            "from vonk_agent_protocol.identifiers import Digest",
        ],
    )
    owner = "agent_protocol/src/vonk_agent_protocol/identifiers.py"
    _write(tmp_path, owner, ['DIGEST_PATTERN = r"^[0-9a-f]{64}$"'])
    rust_owner = "rust/crates/vonk-agent-protocol/src/canonical.rs"
    _write(tmp_path, rust_owner, ['const PATTERN: &str = "sha256:[0-9a-f]{64}";'])
    rust_generated = "rust/crates/vonk-agent-protocol/src/generated.rs"
    _write(tmp_path, rust_generated, ['const PATTERN: &str = "^[0-9a-f]{64}$";'])
    rust_codegen = "rust/crates/vonk-wire-codegen/src/bounds.rs"
    _write(tmp_path, rust_codegen, ['const PATTERN: &str = "^[0-9a-f]{64}$";'])
    rust = "rust/crates/vonk-agent/src/x.rs"
    _write(
        tmp_path,
        rust,
        [
            'const PATTERN: &str = "[0-9a-f]{64}";',
            "if d.len() != 64 || !d.bytes().all(|b| b.is_ascii_hexdigit()) {",
            "if raw.len() == 71",
            "    && raw.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {",
            "if self.ca_sha256.len() != 64",
            "    || !self",
            "        .ca_sha256",
            "        .bytes()",
            "        .all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())",
        ],
    )
    test_source = "control/src/vonk_control/test_x.py"
    _write(tmp_path, test_source, ['PATTERN = r"^[0-9a-f]{64}$"'])
    patch = (
        f"diff --git a/{python} b/{python}\n"
        f"--- a/{python}\n+++ b/{python}\n"
        f"@@ -1,1 +1,4 @@\n"
        f" {_read_line(tmp_path, python, 1)}\n"
        f"+{_read_line(tmp_path, python, 2)}\n"
        f"+{_read_line(tmp_path, python, 3)}\n"
        f"+{_read_line(tmp_path, python, 4)}\n"
        f"diff --git a/{owner} b/{owner}\n"
        f"--- a/{owner}\n+++ b/{owner}\n"
        f"@@ -0,0 +1,1 @@\n+{_read_line(tmp_path, owner, 1)}\n"
        f"diff --git a/{rust_owner} b/{rust_owner}\n"
        f"--- a/{rust_owner}\n+++ b/{rust_owner}\n"
        f"@@ -0,0 +1,1 @@\n+{_read_line(tmp_path, rust_owner, 1)}\n"
        f"diff --git a/{rust_generated} b/{rust_generated}\n"
        f"--- a/{rust_generated}\n+++ b/{rust_generated}\n"
        f"@@ -0,0 +1,1 @@\n+{_read_line(tmp_path, rust_generated, 1)}\n"
        f"diff --git a/{rust_codegen} b/{rust_codegen}\n"
        f"--- a/{rust_codegen}\n+++ b/{rust_codegen}\n"
        f"@@ -0,0 +1,1 @@\n+{_read_line(tmp_path, rust_codegen, 1)}\n"
        f"diff --git a/{rust} b/{rust}\n"
        f"--- a/{rust}\n+++ b/{rust}\n"
        f"@@ -0,0 +1,9 @@\n"
        f"+{_read_line(tmp_path, rust, 1)}\n"
        f"+{_read_line(tmp_path, rust, 2)}\n"
        f"+{_read_line(tmp_path, rust, 3)}\n"
        f"+{_read_line(tmp_path, rust, 4)}\n"
        f"+{_read_line(tmp_path, rust, 5)}\n"
        f"+{_read_line(tmp_path, rust, 6)}\n"
        f"+{_read_line(tmp_path, rust, 7)}\n"
        f"+{_read_line(tmp_path, rust, 8)}\n"
        f"+{_read_line(tmp_path, rust, 9)}\n"
        f"diff --git a/{test_source} b/{test_source}\n"
        f"--- a/{test_source}\n+++ b/{test_source}\n"
        f"@@ -0,0 +1,1 @@\n+{_read_line(tmp_path, test_source, 1)}\n"
    )
    assert inline_digest_patterns(patch, tmp_path) == [
        f"{python}:2",
        f"{python}:3",
        f"{rust}:1",
        f"{rust}:2",
        f"{rust}:4",
        f"{rust}:9",
    ]


def _read_line(root: Path, path: str, number: int) -> str:
    return (root / path).read_text(encoding="utf-8").splitlines()[number - 1]

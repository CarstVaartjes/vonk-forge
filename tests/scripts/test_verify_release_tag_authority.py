from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/release/verify-release-tag-authority"


def _module() -> ModuleType:
    loader = importlib.machinery.SourceFileLoader(
        "verify_release_tag_authority", str(SCRIPT)
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_exact_remote_annotated_tag_authority_is_accepted() -> None:
    module = _module()
    module.validate_observed("a" * 40, "b" * 40, "tag", "a" * 40, "b" * 40)


def test_moved_remote_tag_is_rejected_even_when_it_still_peels_to_source() -> None:
    module = _module()
    source_sha = "b" * 40
    recorded_tag_oid = "a" * 40
    moved_tag_oid = "c" * 40
    assert moved_tag_oid != recorded_tag_oid

    with pytest.raises(module.AuthorityError):
        module.validate_observed(
            recorded_tag_oid, source_sha, "tag", moved_tag_oid, source_sha
        )


def test_lightweight_remote_tag_is_rejected() -> None:
    module = _module()
    source_sha = "b" * 40
    lightweight_oid = source_sha

    with pytest.raises(module.AuthorityError):
        module.validate_observed(
            lightweight_oid, source_sha, "commit", lightweight_oid, source_sha
        )


def test_cli_fetches_verifies_and_accepts_annotated_tag_via_fake_git(
    tmp_path: Path,
) -> None:
    tag_oid = "a" * 40
    source_sha = "b" * 40
    fake_git = tmp_path / "bin/git"
    fake_git.parent.mkdir()
    fake_git.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        "  fetch|update-ref) exit 0 ;;\n"
        '  rev-parse) case "$3" in *"{commit}") echo "'
        + source_sha
        + '" ;; *) echo "'
        + tag_oid
        + '" ;; esac ;;\n'
        '  cat-file) echo "tag" ;;\n'
        "  *) exit 0 ;;\n"
        "esac\n"
    )
    fake_git.chmod(0o755)
    result = subprocess.run(
        [SCRIPT, "v1.2.3", tag_oid, source_sha],
        cwd=tmp_path,
        env={**os.environ, "PATH": str(fake_git.parent) + os.pathsep + os.defpath},
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("tag", "tag_oid", "source_sha"),
    [
        ("latest", "a" * 40, "b" * 40),
        ("v01.2.3", "a" * 40, "b" * 40),
        ("v1.2.3", "A" * 40, "b" * 40),
        ("v1.2.3", "a" * 39, "b" * 40),
        ("v1.2.3", "a" * 40, "B" * 40),
        ("v1.2.3", "a" * 40, "b" * 39),
    ],
)
def test_noncanonical_authority_inputs_fail_before_fetch(
    tmp_path: Path,
    tag: str,
    tag_oid: str,
    source_sha: str,
) -> None:
    marker = tmp_path / "git-called"
    executable = tmp_path / "bin/git"
    executable.parent.mkdir()
    executable.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 99\n")
    executable.chmod(0o755)
    result = subprocess.run(
        [SCRIPT, tag, tag_oid, source_sha],
        cwd=tmp_path,
        env={**os.environ, "PATH": str(executable.parent) + os.pathsep + os.defpath},
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 64
    assert not marker.exists()

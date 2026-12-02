from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = "a" * 40


def _fixture(tmp_path: Path) -> tuple[list[str], dict[str, str], Path]:
    scripts = tmp_path / "scripts/images"
    scripts.mkdir(parents=True)
    (tmp_path / "scripts/release").mkdir()
    for name in ("promote-accepted-channel", "promote-image-aliases"):
        shutil.copy2(ROOT / "scripts/images" / name, scripts / name)
    binary = tmp_path / "bin"
    binary.mkdir()
    log = tmp_path / "log"
    # These stand-ins record boundaries; image copy/rollback has its own tests.
    helpers = {
        tmp_path / "scripts/release/install-release-publication": """#!/usr/bin/env bash
if [[ $1 == publish-recipe-tools ]]; then
  echo "recipe-tools:$*" >> "$LOG"
elif [[ " $* " == *" --preflight-only "* ]]; then
  echo preflight >> "$LOG"
  [[ ${FAIL_PREFLIGHT:-0} != 1 ]]
else
  echo pointer >> "$LOG"
fi
""",
        scripts / "verify-production-alias-postconditions": """#!/usr/bin/env bash
echo stable-authority >> "$LOG"
[[ ${FAIL_AUTHORITY:-0} != 1 ]]
""",
        scripts / "promote-image-aliases": """#!/usr/bin/env bash
echo "aliases:$5" >> "$LOG"
[[ $5 == "$EXPECTED_ALIAS" ]]
shift 7
[[ $1 == --commit ]]
shift
"$@"
""",
        binary / "git": """#!/usr/bin/env bash
if [[ $1 == rev-parse ]]; then echo "$CURRENT_SHA"; fi
if [[ $1 == merge-base ]]; then [[ ${ON_MAIN:-1} == 1 ]]; fi
""",
    }
    for path, content in helpers.items():
        path.write_text(content)
        path.chmod(0o755)
    bundle = tmp_path / "bundle"
    generation = "b" * 64
    release = bundle / "objects/artifacts/dev/releases" / generation / "release.json"
    release.parent.mkdir(parents=True)
    release.write_text(
        json.dumps(
            {
                "images": {
                    role: f"ghcr.io/carstvaartjes/vonk-forge-{role}:dev-sha-{SOURCE}@sha256:{'c' * 64}"
                    for role in ("api", "worker", "litellm")
                }
            }
        )
    )
    (bundle / "publication-plan.json").write_text(
        json.dumps(
            {
                "channel": "dev",
                "source_sha": SOURCE,
                "generation": generation,
            }
        )
    )
    command = [
        str(scripts / "promote-accepted-channel"),
        "run",
        str(bundle),
        str(tmp_path / "acceptance"),
        "d" * 64,
        "r2:bucket",
        "dev",
        "refs/heads/main",
        SOURCE,
        "",
        str(tmp_path / "recipe-tools.tar.gz"),
    ]
    environment = {
        **os.environ,
        "PATH": f"{binary}:{os.environ['PATH']}",
        "LOG": str(log),
        "CURRENT_SHA": SOURCE,
        "EXPECTED_ALIAS": "dev",
    }
    return command, environment, log


def _steps(log: Path) -> list[str]:
    """Each promotion boundary in order; recipe-tools keeps its channel and ref."""
    steps = []
    for line in log.read_text().splitlines():
        words = line.split()
        if line.startswith("recipe-tools:") and "--bundle-only" in words:
            steps.append("recipe-tools-bundle")
        elif line.startswith("recipe-tools:"):
            steps.append("recipe-tools:" + words[words.index("--ref") + 1])
        else:
            steps.append(line)
    return steps


def test_dev_aliases_advance_after_preflight_and_before_pointer(tmp_path: Path) -> None:
    command, environment, log = _fixture(tmp_path)
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _steps(log) == [
        "preflight",
        "recipe-tools-bundle",
        "aliases:dev",
        "pointer",
        "recipe-tools:refs/heads/main",
    ]


def test_accepted_dev_source_promotes_after_main_advanced(tmp_path: Path) -> None:
    """Acceptance outlasts main: an accepted source behind the tip still promotes."""
    command, environment, log = _fixture(tmp_path)
    environment["CURRENT_SHA"] = "f" * 40
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _steps(log) == [
        "preflight",
        "recipe-tools-bundle",
        "aliases:dev",
        "pointer",
        "recipe-tools:refs/heads/main",
    ]


@pytest.mark.parametrize("failure", ["preflight", "source_off_main"])
def test_invalid_candidate_never_advances_aliases(tmp_path: Path, failure: str) -> None:
    command, environment, log = _fixture(tmp_path)
    environment.update(
        {"FAIL_PREFLIGHT": "1"}
        if failure == "preflight"
        else {
            "CURRENT_SHA": "f" * 40,
            "ON_MAIN": "0",
        }
    )
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert log.read_text().splitlines() == ["preflight"]


def test_production_uses_latest_and_checks_release_authority_twice(
    tmp_path: Path,
) -> None:
    command, environment, log = _fixture(tmp_path)
    bundle = Path(command[2])
    plan_path = bundle / "publication-plan.json"
    plan = json.loads(plan_path.read_text())
    plan["channel"] = "stable"
    plan_path.write_text(json.dumps(plan))
    (bundle / "objects/artifacts/dev").rename(bundle / "objects/artifacts/stable")
    command[6:8] = ["stable", "refs/tags/v1.2.3"]
    command[9] = "e" * 40
    environment["EXPECTED_ALIAS"] = "latest"
    result = subprocess.run(
        command,
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert _steps(log) == [
        "preflight",
        "stable-authority",
        "recipe-tools-bundle",
        "aliases:latest",
        "stable-authority",
        "pointer",
        "recipe-tools:refs/tags/v1.2.3",
    ]


def test_production_postcondition_reads_releases_with_the_workflow_token(
    tmp_path: Path,
) -> None:
    """Anonymous release-list calls hit the shared runner rate limit (HTTP 403)."""
    (tmp_path / "scripts/release").mkdir(parents=True)
    authority = tmp_path / "scripts/release/verify-release-tag-authority"
    authority.write_text("#!/usr/bin/env bash\n")
    authority.chmod(0o755)
    binary = tmp_path / "bin"
    binary.mkdir()
    curl = binary / "curl"
    # Answers only an authenticated call, like the API under the runner limit.
    curl.write_text(
        """#!/usr/bin/env bash
[[ " $* " == *" Authorization: Bearer token "* ]] || exit 22
echo '[{"tag_name":"v1.2.3","draft":false,"prerelease":false,"immutable":true}]'
"""
    )
    curl.chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{binary}:{os.environ['PATH']}",
        "GITHUB_API_URL": "https://api.github.example",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_TOKEN": "token",
        "RUNNER_TEMP": str(tmp_path),
    }
    command = [
        str(ROOT / "scripts/images/verify-production-alias-postconditions"),
        "v1.2.3",
        "e" * 40,
        SOURCE,
    ]

    def run(env: dict[str, str]) -> int:
        return subprocess.run(
            command, cwd=tmp_path, env=env, capture_output=True, check=False
        ).returncode

    assert run(environment) == 0
    assert run({**environment, "GITHUB_TOKEN": ""}) != 0

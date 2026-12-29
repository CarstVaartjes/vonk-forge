"""Each version value has one owner; every other spelling follows it.

Kept because a drifted copy (uv, Rust toolchain, Python, image tags, protocol
wheel name) builds and passes locally, then ships a different version.
"""

import os
import re
import tomllib
from pathlib import Path
from typing import Any

import yaml

from tools.single_source_values import tracked_files, violations

ROOT = Path(__file__).resolve().parents[2]


def test_registered_values_have_one_owner() -> None:
    assert violations(ROOT) == []


def test_tracked_files_excludes_worktrees_and_model_cache(tmp_path: Path) -> None:
    (tmp_path / "real.py").write_text("x = 1\n", encoding="utf-8")
    for ignored in (".worktrees/task/real.py", "model-cache/weights.bin", ".dev/tmp"):
        path = tmp_path / ignored
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("ignored\n", encoding="utf-8")
    assert tracked_files(tmp_path) == ["real.py"]


def uv_pin_violations(root: Path, files: list[str]) -> list[str]:
    """One owner, including stale and future literals, across executable inputs."""

    owner_file = root / ".tool-versions"
    rows = (
        [
            row.split()
            for row in owner_file.read_text().splitlines()
            if row.split()[:1] == ["uv"]
        ]
        if owner_file.is_file()
        else []
    )
    if (
        len(rows) != 1
        or len(rows[0]) != 2
        or re.fullmatch(r"\d+\.\d+\.\d+", rows[0][1]) is None
    ):
        return [".tool-versions must own exactly one exact uv release"]
    version = rows[0][1]
    errors = []
    floors = set()
    for file in files:
        if file == ".tool-versions":
            continue
        path = root / file
        try:
            text = path.read_text()
        except UnicodeError:
            continue
        if Path(file).name == "pyproject.toml":
            uv = tomllib.loads(text).get("tool", {}).get("uv", {})
            if "required-version" in uv:
                floor = re.fullmatch(r">=(\d+\.\d+\.\d+)", uv["required-version"])
                floors.add(uv["required-version"])
                if floor is None or tuple(map(int, floor[1].split("."))) > tuple(
                    map(int, version.split("."))
                ):
                    errors.append(
                        f"{file}: uv required-version must be a >= floor at or below the CI owner"
                    )
        for number, line in enumerate(text.splitlines(), 1):
            if re.search(
                r"(?i)\buv(?:[_-]?version)?[\s`\"'=:@/~<>!-]*(?:==)?\d+\.\d+\.\d+", line
            ) or re.search(
                r"ghcr\.io/astral-sh/uv[:@][a-zA-Z0-9]|/uv/releases/download/v?\d+\.\d+\.\d+",
                line,
            ):
                errors.append(f"{file}:{number}: uv version belongs in .tool-versions")
        if file.endswith((".yml", ".yaml")) and "setup-uv@" in text:
            document = yaml.safe_load(text)
            groups = (
                [document["runs"]["steps"]]
                if "runs" in document
                else [job.get("steps", []) for job in document.get("jobs", {}).values()]
            )
            for steps in groups:
                for step in steps:
                    if "setup-uv@" not in step.get("uses", ""):
                        continue
                    options = step.get("with", {})
                    owner = options.get("version-file", "")
                    if (
                        "version" in options
                        or owner not in {".tool-versions", ".vonk-forge/.tool-versions"}
                        or not (root / owner.removeprefix(".vonk-forge/")).is_file()
                    ):
                        errors.append(f"{file}: setup-uv must read the version owner")
    if len(floors) > 1:
        errors.append("uv required-version floors must be equal across projects")
    return errors


def test_uv_has_one_version_owner() -> None:

    files = tracked_files(ROOT)
    assert uv_pin_violations(ROOT, files) == []


def test_rust_toolchain_has_one_owner() -> None:
    channel = tomllib.loads((ROOT / "rust-toolchain.toml").read_text())["toolchain"][
        "channel"
    ]
    manifest = tomllib.loads((ROOT / "Cargo.toml").read_text())
    assert manifest["workspace"]["package"]["rust-version"] == channel
    versioned_install = re.compile(r"rustup toolchain install[ \t]+(?![-\"$])\S")
    # A digit-bounded match: 1.100.0 must not hide inside 11.100.0 or 1.100.04.
    named = re.compile(rf"(?<![\d.]){re.escape(channel)}(?!\d)")
    skipped = {"node_modules", "target", ".venv", ".git"}

    def walk(top: str) -> list[Path]:
        found: list[Path] = []
        for here, dirs, names in os.walk(ROOT / top):
            dirs[:] = [name for name in dirs if name not in skipped]
            found += [Path(here) / name for name in names]
        return found

    candidates = [
        *walk(".github"),
        *walk("scripts"),
        *(path for path in walk("rust") if path.suffix == ".sh"),
        *(
            path
            for top in ("control", "deploy", "nas_setup", "packaging", "install")
            for path in walk(top)
            if path.name.startswith("Dockerfile")
        ),
    ]
    copies = []
    for path in sorted(set(candidates)):
        text = path.read_text(errors="ignore")
        if named.search(text) or versioned_install.search(text):
            copies.append(str(path.relative_to(ROOT)))
    assert copies == [], "name the toolchain only in rust-toolchain.toml"


PYTHON = (ROOT / ".python-version").read_text().strip()


def test_python_version_has_one_owner() -> None:
    """`.python-version` owns the interpreter; every spelling follows it.

    3.12 is allowed only at the adapter-image venv sites the protocol wheel is
    proven on."""
    spelled = re.compile(
        r"--python[= ][\"']?(\d+\.\d+)"
        r"|\"--python\",\s*\"(\d+\.\d+)\""
        r"|python-version: [\"']?(\d+\.\d+)"
        r"|python:(\d+\.\d+)(?:\.\d+)?-"
        r"|PYTHON_VERSION=(\d+\.\d+)"
    )
    adapter_venv = {".github/workflows/ci.yml", "scripts/dev/test-changed"}
    surfaces = {
        "control/Dockerfile",
        "deploy/compose/litellm/Dockerfile",
        "deploy/compose/images.lock.json",
    }
    wrong = [
        f"{path}: {m.group(0)}"
        for path in tracked_files(ROOT)
        if path.startswith((".github/", "install/", "scripts/", "src/"))
        or path in surfaces
        for m in spelled.finditer((ROOT / path).read_text(errors="ignore"))
        if next(g for g in m.groups() if g) != PYTHON
        and not (path in adapter_venv and m.group(0).endswith("3.12"))
    ]
    assert wrong == []


def test_python_targets_agree_across_projects() -> None:
    """CI runs Python 3.15; the agent protocol wheel also runs on adapter 3.12.

    So three projects require 3.15 and the protocol wheel requires 3.12. Ruff
    checks the protocol at its own 3.12 floor and the projects at py314, which
    rejects PEP 810 `lazy import`.
    """

    def load(path: str) -> dict[str, Any]:
        return tomllib.loads((ROOT / path).read_text())

    root = load("pyproject.toml")
    for path in (
        "pyproject.toml",
        "control/pyproject.toml",
        "nas_setup/pyproject.toml",
        "qualification/pyproject.toml",
    ):
        assert load(path)["project"]["requires-python"] == f">={PYTHON}", path
    protocol = load("agent_protocol/pyproject.toml")
    assert protocol["project"]["requires-python"] == ">=3.12"
    targets = root["tool"]["ruff"]["per-file-target-version"]
    assert targets["agent_protocol/**"] == "py312"
    assert root["tool"]["ruff"]["target-version"] == "py314"
    environments = root["tool"]["pyright"]["executionEnvironments"]
    assert {"root": "agent_protocol/src", "pythonVersion": "3.12"}.items() <= (
        environments[0].items()
    )
    assert root["tool"]["pyright"]["pythonVersion"] == PYTHON

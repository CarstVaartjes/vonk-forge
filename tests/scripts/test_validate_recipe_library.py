from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import types
from importlib.machinery import SourceFileLoader
from importlib.resources import files
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Annotated

import pytest
from pydantic import Field, TypeAdapter
from vonk_forge_contracts import read_recipe

from vonk_control.harnesses import canonical

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "recipes" / "validate-recipe-library"
_configured_library = os.environ.get("VONK_RECIPE_LIBRARY_ROOT")
_sibling_library = ROOT.parent / "vonk-forge-recipes"
CANDIDATE = (
    Path(_configured_library)
    if _configured_library
    else _sibling_library
    if _sibling_library.is_dir()
    else None
)


_VALIDATOR_LOADER = SourceFileLoader("validate_recipe_library", str(SCRIPT))
_VALIDATOR_SPEC = spec_from_loader(_VALIDATOR_LOADER.name, _VALIDATOR_LOADER)
assert _VALIDATOR_SPEC is not None
assert _VALIDATOR_SPEC.loader is not None
_VALIDATOR = module_from_spec(_VALIDATOR_SPEC)
_VALIDATOR_SPEC.loader.exec_module(_VALIDATOR)


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def _candidate_library_or_skip() -> Path:
    if CANDIDATE is None or not CANDIDATE.is_dir():
        pytest.skip("central contract recipe-library fixture is unavailable")
    return CANDIDATE


def test_secret_scan_rejects_decoy_in_recipe_source(tmp_path: Path) -> None:
    library = tmp_path / "library"
    source = library / "recipes" / "producer.py"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"github_pat_producer-decoy")

    with pytest.raises(_VALIDATOR.LibraryValidationError):
        _VALIDATOR._scan_secrets(library, tmp_path / "platform")
    source.write_bytes(b"public_recipe = True\n")
    _VALIDATOR._scan_secrets(library, tmp_path / "platform")


def test_secret_scan_rejects_decoy_in_recipe_package(tmp_path: Path) -> None:
    library = tmp_path / "library"
    package = library / "packages" / "producer.tar.gz"
    package.parent.mkdir(parents=True)
    payload = b"github_pat_package-decoy"
    member = tarfile.TarInfo("recipe.json")
    member.size = len(payload)
    with tarfile.open(package, mode="w:gz") as archive:
        archive.addfile(member, io.BytesIO(payload))

    with pytest.raises(_VALIDATOR.LibraryValidationError):
        _VALIDATOR._scan_secrets(library, tmp_path / "platform")
    payload = b"public_recipe = True\n"
    member.size = len(payload)
    with tarfile.open(package, mode="w:gz") as archive:
        archive.addfile(member, io.BytesIO(payload))
    _VALIDATOR._scan_secrets(library, tmp_path / "platform")


def test_secret_scan_excludes_nested_platform_checkout(tmp_path: Path) -> None:
    library = tmp_path / "library"
    platform = library / ".vonk-forge"
    fixture = platform / "tests" / "fixture.txt"
    fixture.parent.mkdir(parents=True)
    fixture.write_bytes(b"github_pat_platform-fixture-text")

    _VALIDATOR._scan_secrets(library, platform)


def test_canonical_harness_loader_uses_exact_platform_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = types.ModuleType("vonk_control")
    stale_harnesses = types.ModuleType("vonk_control.harnesses")
    stale_metadata = types.ModuleType("vonk_control.harnesses.canonical_metadata")
    setattr(  # noqa: B010 - a synthetic module has no declared attributes
        stale_metadata,
        "canonical_harness",
        lambda _slug: (_ for _ in ()).throw(
            AssertionError("stale package authority was imported")
        ),
    )
    monkeypatch.setitem(sys.modules, "vonk_control", stale)
    monkeypatch.setitem(sys.modules, "vonk_control.harnesses", stale_harnesses)
    monkeypatch.setitem(
        sys.modules, "vonk_control.harnesses.canonical_metadata", stale_metadata
    )

    canonical = _VALIDATOR._canonical_harness_from(ROOT)
    assert canonical("vllm").slug == "vllm"
    assert "distributed" in canonical("vllm").topology_modes


def test_selected_model_payload_requires_exact_path_digest_and_size() -> None:
    body = b"model payload"
    digest = hashlib.sha256(body).hexdigest()
    identity = {("weights/model.pt", digest, len(body))}

    assert _VALIDATOR._matches_selected_model_file(
        "weights/model.pt",
        body,
        model_files=identity,
    )
    assert not _VALIDATOR._matches_selected_model_file(
        "adapters/example/model.pt",
        body,
        model_files=identity,
    )
    assert not _VALIDATOR._matches_selected_model_file(
        "weights/model.pt",
        body + b" altered",
        model_files=identity,
    )


def test_selected_model_payload_does_not_strip_context_prefix() -> None:
    body = b"model payload"
    identity = {("weights/model.pt", hashlib.sha256(body).hexdigest(), len(body))}

    assert not _VALIDATOR._matches_selected_model_file(
        "adapters/example/weights/model.pt",
        body,
        model_files=identity,
    )


# Builds and validates the whole contract recipe-library snapshot end to end;
# ~12-13 s alone on CI runners.
@pytest.mark.slow(30)
def test_contract_recipe_library_snapshot_is_validated_end_to_end() -> None:
    candidate = _candidate_library_or_skip()
    result = _run(
        "--library-root",
        str(candidate),
        "--platform-root",
        str(ROOT),
        "--json",
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["schema_version"] == 2
    assert report["recipe_count"] == len(list((candidate / "recipes").glob("*.json")))
    assert report["package_check"] == "identity-verified"
    assert report["contract_source"] == "contracts/"


def test_contract_recipe_library_rejects_an_archive_without_recipe_entrypoint(
    tmp_path: Path,
) -> None:
    candidate = _candidate_library_or_skip()
    library = tmp_path / "library"
    library.mkdir()
    for directory in ("models", "recipes", "contracts"):
        (library / directory).symlink_to(
            candidate / directory, target_is_directory=True
        )
    package_dir = library / "packages"
    package_dir.mkdir()
    for source in (candidate / "packages").glob("*.tar.gz"):
        shutil.copy2(source, package_dir / source.name)

    recipe_path = None
    recipe_document = None
    for path in sorted((candidate / "recipes").glob("*.json")):
        document = json.loads(path.read_text())
        package_path = candidate / "packages" / f"{path.stem}.tar.gz"
        if package_path.is_file():
            recipe_path = path
            recipe_document = document
            break
    if recipe_path is None or recipe_document is None:
        pytest.fail("current recipe library has no packaged build recipe fixture")
    recipe_slug = recipe_path.stem
    context_path = recipe_document["execution"]["build"]["context"]["path"]
    shutil.copytree(candidate / context_path, library / context_path)
    package_name = f"{recipe_slug}.tar.gz"
    source_package = candidate / "packages" / package_name
    if not source_package.is_file():
        pytest.skip(f"candidate package is unavailable: {package_name}")
    invalid_package = io.BytesIO()
    with (
        tarfile.open(source_package, mode="r:gz") as source_archive,
        tarfile.open(fileobj=invalid_package, mode="w:gz") as target_archive,
    ):
        for member in source_archive.getmembers():
            if member.name == "recipe.json":
                continue
            payload = source_archive.extractfile(member)
            target_archive.addfile(member, payload)
    invalid_bytes = invalid_package.getvalue()
    (package_dir / package_name).unlink()
    (package_dir / package_name).write_bytes(invalid_bytes)

    index = json.loads((candidate / "catalog-index.json").read_text())
    for row in index["recipes"]:
        if row["document"]["identity"]["slug"] == recipe_slug:
            row["package"]["sha256"] = hashlib.sha256(invalid_bytes).hexdigest()
            row["package"]["expected_bytes"] = len(invalid_bytes)
            break
    (library / "catalog-index.json").write_text(json.dumps(index))

    result = _run(
        "--library-root",
        str(library),
        "--platform-root",
        str(ROOT),
    )

    assert result.returncode != 0
    assert "exactly one recipe.json entrypoint" in result.stderr


def _recipe(environment: dict[str, str], *choices: dict[str, str]):
    """The example recipe with one plain/tuned option per tuned env."""

    document = json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples", "recipe-source-build.json")
        .read_text(encoding="utf-8")
    )
    document["runtime"]["environment"] = [
        {"name": name, "value": value} for name, value in environment.items()
    ]
    document["options"] = [
        {
            "name": f"mode{index}",
            "label": "Mode",
            "help": "How it runs.",
            "choices": [
                {"value": "plain", "label": "Plain", "help": "Stock.", "default": True},
                {"value": "tuned", "label": "Tuned", "help": "Tuned.", "env": env},
            ],
        }
        for index, env in enumerate(choices)
    ]
    return read_recipe(document)


def test_a_recipe_option_choice_gets_the_platform_environment_policy() -> None:
    path = Path("recipes/example.json")
    _VALIDATOR._validate_recipe_runtime(_recipe({}, {"TUNED_MODE": "1"}), path, ROOT)
    with pytest.raises(_VALIDATOR.LibraryValidationError):
        _VALIDATOR._validate_recipe_runtime(_recipe({}, {"HOME": "/tmp"}), path, ROOT)


def test_a_recipe_without_options_gets_the_compiled_runtime_check() -> None:
    """Wrong implementation: an option-less recipe returned before compiling."""

    with pytest.raises(_VALIDATOR.LibraryValidationError):
        _VALIDATOR._validate_recipe_runtime(
            _recipe({"HOME": "/tmp"}), Path("recipes/example.json"), ROOT
        )


def test_the_compiled_runtime_is_checked_against_the_launch_plan_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wrong implementation: the edge compiled the environment and discarded
    it, so a launch plan rule (the retired 128-entry cap) refused a recipe
    only at install. Today no plan rule is tighter than the recipe contract,
    so a stand-in rule proves the edge applies the plan's own types."""

    path = Path("recipes/example.json")
    recipe = _recipe({"CREATOR_FLAG": "1"})
    _VALIDATOR._validate_recipe_runtime(recipe, path, ROOT)
    monkeypatch.setattr(
        canonical,
        "_WIRE_ENVIRONMENT",
        TypeAdapter(Annotated[canonical.CompiledEnvironment, Field(max_length=1)]),
    )
    with pytest.raises(_VALIDATOR.LibraryValidationError):
        _VALIDATOR._validate_recipe_runtime(recipe, path, ROOT)


def test_option_choices_are_checked_in_combination() -> None:
    """Wrong implementation: choices were tried one at a time, so a pair that
    is valid alone but refused together reached the Controller untested."""

    path = Path("recipes/example.json")
    base = {f"BASE_{index:03}": "1" for index in range(70)}
    first = {f"FIRST_{index:02}": "1" for index in range(32)}
    second = {f"SECOND_{index:02}": "1" for index in range(32)}
    _VALIDATOR._validate_recipe_runtime(_recipe(base, first), path, ROOT)
    _VALIDATOR._validate_recipe_runtime(_recipe(base, second), path, ROOT)
    with pytest.raises(_VALIDATOR.LibraryValidationError):
        _VALIDATOR._validate_recipe_runtime(_recipe(base, first, second), path, ROOT)


def test_a_launcher_under_another_name_fails_validation_with_the_fix() -> None:
    wrapper = "/opt/vonk/bin/vllm"

    assert _VALIDATOR._launcher_error(wrapper, wrapper, "vllm") is None
    message = _VALIDATOR._launcher_error("/opt/vonk/bin/vllm-api", wrapper, "vllm")
    assert message is not None
    assert wrapper in message
    assert "vllm-api" in message
    # A launcher the base image ships is not the recipe's to install.
    assert (
        _VALIDATOR._launcher_error(
            "/opt/vonk/bin/trtllm-serve",
            "/usr/local/bin/trtllm-serve",
            "tensorrt-llm",
        )
        is None
    )

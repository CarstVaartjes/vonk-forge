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
from collections.abc import Sequence
from importlib.machinery import SourceFileLoader
from importlib.resources import files
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any

import pytest
from vonk_forge_contracts import read_recipe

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


def _one_recipe_library(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    """The built candidate cut down to its first packaged Recipe, read from its index row."""

    candidate = _candidate_library_or_skip()
    index = json.loads((candidate / "catalog-index.json").read_text())
    row = index["recipes"][0]
    library = tmp_path / "library"
    (library / "recipes").mkdir(parents=True)
    (library / "packages").mkdir()
    for directory in ("models", "contracts"):
        (library / directory).symlink_to(
            candidate / directory, target_is_directory=True
        )
    for path in (row["source_path"], row["package"]["path"]):
        shutil.copy2(candidate / path, library / path)
    index["recipes"] = [row]
    return library, index


def _write_index(library: Path, index: dict[str, Any]) -> None:
    (library / "catalog-index.json").write_text(json.dumps(index))


def test_the_index_row_not_the_authored_file_is_the_validated_recipe(
    tmp_path: Path,
) -> None:
    library, index = _one_recipe_library(tmp_path)
    _write_index(library, index)
    (library / index["recipes"][0]["source_path"]).write_text('{"authored": true}')

    assert (
        _run("--library-root", str(library), "--platform-root", str(ROOT)).returncode
        == 0
    )


def test_an_index_row_whose_digest_does_not_match_its_document_fails(
    tmp_path: Path,
) -> None:
    library, index = _one_recipe_library(tmp_path)
    index["recipes"][0]["content_sha256"] = "0" * 64
    _write_index(library, index)

    assert (
        _run("--library-root", str(library), "--platform-root", str(ROOT)).returncode
        != 0
    )


def test_catalog_index_minor_contract_version_drift_fails(tmp_path: Path) -> None:
    library, index = _one_recipe_library(tmp_path)
    major = index["contract_version"].split(".")[0]
    index["contract_version"] = f"{major}.999.0"
    _write_index(library, index)

    result = _run("--library-root", str(library), "--platform-root", str(ROOT))
    assert result.returncode != 0
    assert "contract_version" in result.stderr


def test_an_authored_file_without_an_index_row_fails(tmp_path: Path) -> None:
    library, index = _one_recipe_library(tmp_path)
    _write_index(library, index)
    (library / "recipes" / "unbuilt.json").write_text("{}")

    assert (
        _run("--library-root", str(library), "--platform-root", str(ROOT)).returncode
        != 0
    )


def test_contract_recipe_library_rejects_an_archive_without_recipe_entrypoint(
    tmp_path: Path,
) -> None:
    library, index = _one_recipe_library(tmp_path)
    row = index["recipes"][0]
    package = library / row["package"]["path"]
    invalid_package = io.BytesIO()
    with (
        tarfile.open(package, mode="r:gz") as source_archive,
        tarfile.open(fileobj=invalid_package, mode="w:gz") as target_archive,
    ):
        for member in source_archive.getmembers():
            if member.name == "recipe.json":
                continue
            payload = source_archive.extractfile(member)
            target_archive.addfile(member, payload)
    invalid_bytes = invalid_package.getvalue()
    package.write_bytes(invalid_bytes)
    row["package"]["sha256"] = hashlib.sha256(invalid_bytes).hexdigest()
    row["package"]["expected_bytes"] = len(invalid_bytes)
    _write_index(library, index)

    result = _run("--library-root", str(library), "--platform-root", str(ROOT))

    assert result.returncode != 0
    assert "exactly one recipe.json entrypoint" in result.stderr


def _recipe(
    environment: dict[str, str],
    *choices: Any,
    key: str = "env",
    arguments: Sequence[dict[str, str]] = (),
):
    """The example recipe with one plain/tuned option per tuned env (or, with
    ``key="args"``, per tuned argument list), plus extra base ``arguments``."""

    document = json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples", "recipe-source-build.json")
        .read_text(encoding="utf-8")
    )
    document["runtime"]["arguments"].extend(arguments)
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
                {"value": "tuned", "label": "Tuned", "help": "Tuned.", key: env},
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


def test_option_choices_are_checked_in_combination() -> None:
    """Wrong implementation: choices were tried one at a time, so a pair that
    is valid alone but refused together reached the Controller untested. The
    worst combination (each option's largest choice) catches it: here the
    merged runtime's argument cap (128), which each choice stays under alone."""

    path = Path("recipes/example.json")

    def arguments(prefix: str) -> list[dict[str, str]]:
        return [{"name": f"{prefix}-{index:02}", "value": "1"} for index in range(32)]

    def recipe(*choices: list[dict[str, str]]):
        base = [{"name": f"base-{index:03}", "value": "1"} for index in range(70)]
        return _recipe({}, *choices, key="args", arguments=base)

    _VALIDATOR._validate_recipe_runtime(recipe(arguments("first")), path, ROOT)
    _VALIDATOR._validate_recipe_runtime(recipe(arguments("second")), path, ROOT)
    with pytest.raises(_VALIDATOR.LibraryValidationError):
        _VALIDATOR._validate_recipe_runtime(
            recipe(arguments("first"), arguments("second")), path, ROOT
        )


def test_worst_option_choice_ranks_argument_bytes_not_environment_count() -> None:
    """Wrong implementation: ranking by environment count picks the env-heavy
    choice, whose small argument list stays under the cap when combined with
    the other option, and misses the argument-heavy combination the platform
    refuses."""

    path = Path("recipes/example.json")

    def arguments(prefix: str, count: int) -> list[dict[str, str]]:
        return [
            {"name": f"{prefix}-{index:02}", "value": "1"} for index in range(count)
        ]

    document = json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples", "recipe-source-build.json")
        .read_text(encoding="utf-8")
    )
    document["runtime"]["arguments"].extend(arguments("base", 70))
    document["runtime"]["environment"] = []
    document["options"] = [
        {
            "name": "first",
            "label": "First",
            "help": "First option.",
            "choices": [
                {"value": "plain", "label": "Plain", "help": "Stock.", "default": True},
                {
                    "value": "env-heavy",
                    "label": "Env heavy",
                    "help": "Many environment entries.",
                    "args": arguments("small", 1),
                    "env": {
                        "TUNED_MODE_0": "1",
                        "TUNED_MODE_1": "2",
                        "TUNED_MODE_2": "3",
                    },
                },
                {
                    "value": "arg-heavy",
                    "label": "Argument heavy",
                    "help": "Many argument bytes.",
                    "args": arguments("big", 32),
                },
            ],
        },
        {
            "name": "second",
            "label": "Second",
            "help": "Second option.",
            "choices": [
                {"value": "plain", "label": "Plain", "help": "Stock.", "default": True},
                {
                    "value": "tuned",
                    "label": "Tuned",
                    "help": "Many argument bytes.",
                    "args": arguments("second", 32),
                },
            ],
        },
    ]
    recipe = read_recipe(document)

    with pytest.raises(_VALIDATOR.LibraryValidationError) as raised:
        _VALIDATOR._validate_recipe_runtime(recipe, path, ROOT)

    message = str(raised.value)
    assert "first=arg-heavy" in message
    assert "second=tuned" in message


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


def test_model_files_for_only_some_roles_fail_validation() -> None:
    """Wrong implementation: a role's own files pass, although every Spark gets
    the whole model and the other role's files are then removed as unused."""

    def recipe(file_roles: list[str]):
        document = _recipe({}).model_dump(mode="json")
        topology = document["topology"]
        topology["node_count"] = topology["parallelism"]["tensor"] = 2
        worker = {**topology["roles"][0], "name": "worker", "endpoint_owner": False}
        topology["roles"].append(worker)
        topology["start_order"].append("worker")
        document["models"][0]["files"][0]["roles"] = file_roles
        return read_recipe(document)

    assert _VALIDATOR._role_files_error(recipe(["worker", "entrypoint"])) is None
    assert _VALIDATOR._role_files_error(recipe(["entrypoint"])) is not None

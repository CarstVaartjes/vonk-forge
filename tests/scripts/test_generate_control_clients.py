"""The control client generator keeps every output under --output-root."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _module():
    loader = importlib.machinery.SourceFileLoader(
        "generate_control_clients_output_root",
        str(ROOT / "scripts/dev/generate-control-clients"),
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_output_root_keeps_browser_documents_and_typescript_out_of_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wrong implementation: --output-root still overwrites the checkout's
    browser OpenAPI and generated TypeScript client."""

    module = _module()
    checkout = tmp_path / "checkout"
    destination = tmp_path / "output"
    sentinels = {
        checkout / "control/openapi.json": "checkout browser contract\n",
        checkout / "control/web/src/api/generated.d.ts": "checkout typescript\n",
        checkout / "control/web/src/api/vocabulary.generated.ts": (
            "checkout vocabulary\n"
        ),
        checkout / "src/cluster_profiles/schemas/control-openapi.json": (
            "checkout cli contract\n"
        ),
    }
    for path, content in sentinels.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (checkout / "tools/openapi-client/node_modules/.package-lock.json").parent.mkdir(
        parents=True, exist_ok=True
    )
    (checkout / "tools/openapi-client/node_modules/.package-lock.json").write_text(
        "{}\n", encoding="utf-8"
    )

    monkeypatch.setattr(module, "ROOT", checkout)
    monkeypatch.setattr(
        module,
        "OPENAPI",
        checkout / "control/openapi.json",
    )
    monkeypatch.setattr(
        module,
        "PYTHON_OUTPUT",
        checkout / "src/cluster_profiles/generated_control",
    )
    monkeypatch.setattr(
        module,
        "CLI_OPENAPI_OUTPUT",
        checkout / "src/cluster_profiles/schemas/control-openapi.json",
    )
    monkeypatch.setattr(
        module,
        "TYPESCRIPT_OUTPUT",
        checkout / "control/web/src/api/generated.d.ts",
    )
    monkeypatch.setattr(
        module,
        "TYPESCRIPT_VOCABULARY",
        checkout / "control/web/src/api/vocabulary.generated.ts",
    )
    browser_schema = {"paths": {}}
    cli_schema = {"paths": {}}
    monkeypatch.setattr(module, "cli_update_contract_schema", lambda: {"paths": {}})
    monkeypatch.setattr(module, "_schema", lambda **_kwargs: browser_schema)
    monkeypatch.setattr(module, "cli_schema", lambda: cli_schema)
    monkeypatch.setattr(module, "_use_httpx2", lambda _path: None)
    monkeypatch.setattr(module, "_normalize_generated_text", lambda _path: None)
    runs: list[list[str]] = []

    def fake_run(command: list[str]) -> None:
        runs.append(command)
        if command[-3].endswith("generate-types.mjs"):
            Path(command[-1]).write_text("generated typescript\n", encoding="utf-8")

    monkeypatch.setattr(module, "_run", fake_run)
    monkeypatch.setattr(
        "sys.argv",
        [
            "generate-control-clients",
            "--output-root",
            str(destination),
        ],
    )

    module.main()

    for path, content in sentinels.items():
        assert path.read_text(encoding="utf-8") == content
    browser_output = destination / "control/openapi.json"
    assert json.loads(browser_output.read_text(encoding="utf-8")) == browser_schema
    assert (
        json.loads(
            (
                destination / "src/cluster_profiles/schemas/control-openapi.json"
            ).read_text(encoding="utf-8")
        )
        == cli_schema
    )
    typescript_output = destination / "control/web/src/api/generated.d.ts"
    assert typescript_output.read_text(encoding="utf-8") == "generated typescript\n"
    vocabulary_output = destination / "control/web/src/api/vocabulary.generated.ts"
    assert (
        vocabulary_output.read_text(encoding="utf-8") == module.typescript_vocabulary()
    )
    assert any(
        command[-3].endswith("generate-types.mjs")
        and command[-1] == str(typescript_output)
        and command[-2] == str(browser_output)
        for command in runs
    )

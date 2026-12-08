from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from importlib.resources import files
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any

import check_environment
import pytest
from vonk_forge_contracts import read_recipe

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "dev" / "qualify-recipe"


def _library_root() -> Path:
    candidates = []
    configured = os.environ.get("VONK_RECIPE_CANONICAL_ROOT")
    if configured:
        candidates.append(Path(configured))
    candidates.extend(
        (
            Path("/opt/vonk-forge-recipes"),
            Path("/private/tmp/vonk-forge-recipes-canonical"),
        )
    )
    for candidate in candidates:
        if (candidate / "contracts" / "src" / "vonk_forge_contracts").is_dir() and (
            candidate / "recipes"
        ).is_dir():
            # A stale index would make the qualifier rebuild (minutes) inside the test.
            if not check_environment.catalog_is_current(candidate):
                pytest.skip(f"run scripts/build-recipe-library {candidate}")
            return candidate
    pytest.skip(
        "a published schema-2 recipe checkout is required for qualifier integration tests"
    )


def _recipes(root: Path) -> list[Path]:
    return sorted((root / "recipes").glob("*.json"))


def _run(recipe: Path, library_root: Path) -> dict[str, Any]:
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--recipe",
            str(recipe),
            "--library-root",
            str(library_root),
            "--platform-root",
            str(ROOT),
            "--level",
            "structural",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout)


def test_archive_safety_rejects_traversal_and_reserved_payload_namespaces() -> None:
    namespace = __import__("runpy").run_path(str(SCRIPT))
    safe_member = namespace["_safe_member"]
    safe_member("adapters/example/Dockerfile")
    safe_member("adapters/example/weights.pt")
    for member in (
        "../escape",
        "/absolute",
        "weights/model.safetensors",
        "oci/image.tar",
    ):
        with pytest.raises(namespace["QualificationError"]):
            safe_member(member)


def test_structural_qualification_uses_dynamic_published_catalog() -> None:
    root = _library_root()
    recipes = _recipes(root)
    assert recipes
    payload = _run(recipes[0], root)
    assert payload["status"] == "passed"
    assert payload["physical_claim"] is False
    validator = payload["independent_validator"]
    assert validator["status"] == "passed"
    assert validator["recipe_count"] == len(recipes)
    assert validator["recipe_count"] > 0


# Each structural run revalidates the whole published library (~4 s), once per
# contract shape.
@pytest.mark.slow(40)
def test_structural_examples_cover_service_job_and_dual_contracts() -> None:
    root = _library_root()
    selected: dict[str, Path] = {}
    index = json.loads((root / "catalog-index.json").read_text(encoding="utf-8"))
    for row in index["recipes"]:
        # The built row is the published Recipe; the authored file only names it.
        path, document = root / row["source_path"], row["document"]
        adapter = document["interfaces"][0]["adapter"]
        topology = document["topology"]["node_count"] > 1
        selected.setdefault("service", path) if adapter == "openai" else None
        selected.setdefault("job", path) if adapter != "openai" else None
        selected.setdefault("dual", path) if topology else None
    assert {"service", "job", "dual"} <= selected.keys()
    for path in selected.values():
        payload = _run(path, root)
        assert payload["passed"] is True
        assert payload["physical_claim"] is False
        if path == selected.get("dual"):
            assert payload["compiled_roles"] > 1


def test_qualifier_runs_declared_local_http_serving_checks() -> None:
    root = _library_root()
    recipe = root / "recipes" / "qwen3-8-27b-nvfp4-dspark-sglang-single.json"
    if not recipe.is_file():
        pytest.skip("the v1.0.3 GLM/Qwen producer fixture is unavailable")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._write({"data": [{"id": "qwen3-8-27b"}]})

        def do_POST(self) -> None:
            size = int(self.headers["Content-Length"] or 0)
            json.loads(self.rfile.read(size))
            self._write(
                {
                    "choices": [{"message": {"content": "fixture response"}}],
                    "usage": {"completion_tokens": 1},
                }
            )

        def _write(self, payload: dict[str, object]) -> None:
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--recipe",
                str(recipe),
                "--library-root",
                str(root),
                "--platform-root",
                str(ROOT),
                "--level",
                "structural",
                "--serving-url",
                f"http://127.0.0.1:{server.server_port}",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        server.shutdown()
        worker.join(timeout=2)
    assert result.returncode == 0, result.stderr or result.stdout
    payload = json.loads(result.stdout)
    assert payload["serving"]["scope"] == "local-http"
    assert len(payload["serving"]["checks"]) == 2


def test_qualifier_reports_a_failed_local_http_serving_check() -> None:
    root = _library_root()
    recipe = root / "recipes" / "qwen3-8-27b-nvfp4-dspark-sglang-single.json"
    if not recipe.is_file():
        pytest.skip("the v1.0.3 GLM/Qwen producer fixture is unavailable")

    healthy = [False]

    class FailureHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self._write({"data": [{"id": "qwen3-8-27b"}]})

        def do_POST(self) -> None:
            size = int(self.headers["Content-Length"] or 0)
            self.rfile.read(size)
            self._write(
                {
                    "choices": [
                        {
                            "message": {
                                "content": "fixture response" if healthy[0] else ""
                            }
                        }
                    ],
                    "usage": {"completion_tokens": 1},
                }
            )

        def _write(self, payload: dict[str, object]) -> None:
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), FailureHandler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--recipe",
                str(recipe),
                "--library-root",
                str(root),
                "--platform-root",
                str(ROOT),
                "--level",
                "structural",
                "--serving-url",
                f"http://127.0.0.1:{server.server_port}",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert result.returncode == 1
        healthy[0] = True
        recovered = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--recipe",
                str(recipe),
                "--library-root",
                str(root),
                "--platform-root",
                str(ROOT),
                "--level",
                "structural",
                "--serving-url",
                f"http://127.0.0.1:{server.server_port}",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        assert recovered.returncode == 0, recovered.stderr or recovered.stdout
    finally:
        server.shutdown()
        worker.join(timeout=2)
    assert result.returncode == 1


def test_container_gate_reports_environment_without_spark_claim(tmp_path: Path) -> None:
    root = _library_root()
    recipe = _recipes(root)[0]
    engine = tmp_path / "engine"
    engine.write_text("#!/bin/sh\nprintf '%s\\n' amd64\n", encoding="utf-8")
    engine.chmod(0o755)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--recipe",
            str(recipe),
            "--library-root",
            str(root),
            "--platform-root",
            str(ROOT),
            "--level",
            "container",
            "--engine",
            str(engine),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 3
    payload = json.loads(result.stdout)
    assert payload["status"] == "environment-limited"
    assert payload["required_architecture"] == "arm64"
    assert payload["physical_claim"] is False


def test_container_gate_refuses_without_production_launch_adapter(
    tmp_path: Path,
) -> None:
    root = _library_root()
    engine = tmp_path / "engine.py"
    log = tmp_path / "engine.log"
    engine.write_text(
        f"""#!/usr/bin/env python3
import sys
from pathlib import Path
args=sys.argv[1:]
Path({str(log)!r}).open('a', encoding='utf-8').write(' '.join(args)+'\\n')
if args[:1] == ['info']:
    print('arm64')
""",
        encoding="utf-8",
    )
    engine.chmod(0o755)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--recipe",
            str(_recipes(root)[0]),
            "--library-root",
            str(root),
            "--platform-root",
            str(ROOT),
            "--level",
            "container",
            "--engine",
            str(engine),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 3
    payload = json.loads(result.stdout)
    assert payload["status"] == "environment-limited"
    assert "production CompiledExecutionPlan" in payload["detail"]
    engine_log = log.read_text(encoding="utf-8")
    assert "info" in engine_log
    assert " run " not in engine_log


def _qualify_module() -> Any:

    loader = SourceFileLoader("vonk_qualify_recipe_audio", str(SCRIPT))
    spec = spec_from_loader(loader.name, loader)
    assert spec is not None
    module = module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    return module


def test_qualifier_runs_the_audio_serving_checks_of_the_contract_example() -> None:
    """The qualifier's multipart, fixture and audio-assertion paths, with no checkout.

    Reads the contract's own ``recipe-audio-serving`` example, so it runs in CI
    wherever the contracts are installed (the library-root tests above skip there).
    """

    rate = 16000
    data = b"\x00\x00" * rate
    audio = (
        b"RIFF"
        + struct.pack("<I", 36 + len(data))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
        + b"data"
        + struct.pack("<I", len(data))
        + data
    )

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"] or 0))
            if self.path == "/v1/audio/transcriptions":
                assert self.headers["Content-Type"].startswith("multipart/form-data")
                body, kind = b'{"text":"ask not"}', "application/json"
            elif self.path == "/v1/audio/speech":
                body, kind = audio, "audio/wav"
            else:
                body, kind = (
                    json.dumps(
                        {
                            "choices": [{"message": {"content": "a picture"}}],
                            "usage": {"completion_tokens": 1},
                        }
                    ).encode(),
                    "application/json",
                )
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    document = json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples", "recipe-audio-serving.json")
        .read_text(encoding="utf-8")
    )
    recipe = read_recipe(document)
    module = _qualify_module()
    assert {"transcription.nonempty", "speech.audio"} <= module.SUPPORTED_CHECKS
    fixture = "qualification/fixtures/jfk-inaugural-10s.wav"
    assert {
        path
        for check in recipe.validation.serving.checks
        for path in check.fixture_paths()
    } == {fixture}

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        inputs = SimpleNamespace(
            recipe=recipe, package=SimpleNamespace(files={fixture: audio})
        )
        args = SimpleNamespace(
            serving_url=f"http://127.0.0.1:{server.server_port}",
            platform_root=ROOT,
            library_root=ROOT / "no-library",
            timeout_seconds=10.0,
        )
        report = module._run_declared_serving_checks(inputs, args)
    finally:
        server.shutdown()
        thread.join(timeout=30)
    assert report["status"] == "passed"
    shapes = {item["check"]: item["response_shape"] for item in report["checks"]}
    assert shapes == {
        "chat": "chat.completion",
        "transcribe": "audio.transcription",
        "speak": "audio.speech",
    }


def test_an_argument_bound_to_a_setting_reads_as_the_setting_value() -> None:
    """``default_output_tokens`` may name a runtime argument; its launched integer is the budget."""

    recipe = read_recipe(
        json.loads(
            files("vonk_forge_contracts")
            .joinpath("examples", "recipe-options.json")
            .read_text(encoding="utf-8")
        )
    )
    value = _qualify_module()._argument_value(recipe)

    assert value("max-model-len") == 1024  # settings.context_tokens
    assert value("language-model-only") is None  # the default choice's boolean
    assert value("unknown-option") is None  # a string
    assert value("absent") is None

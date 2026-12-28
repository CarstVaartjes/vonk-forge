from __future__ import annotations

import copy
import json
from importlib.resources import files
from types import SimpleNamespace
from typing import Any, cast

import pytest
from vonk_forge_contracts import (
    ModelDefinition,
    document_sha256,
    read_model,
    read_recipe,
)
from vonk_forge_contracts.model import ModelSource

from vonk_control.harnesses.canonical import (
    _distributed_args,
    compile_canonical_harness,
)
from vonk_control.harnesses.canonical_metadata import CANONICAL_HARNESSES
from vonk_control.harnesses.errors import HarnessCompileError
from vonk_control.recipe_operations.runtime_specs import (
    RecipeRuntimeSpecError,
    compile_runtime_spec,
)
from vonk_control.runtime.writable_paths import (
    MODEL_REVISION_ENVIRONMENT_NAME,
    effective_environment,
    environment,
    telemetry_contract,
    writable_paths,
)

BUILTINS = (
    "vllm",
    "sglang",
    "tensorrt-llm",
    "llama-cpp",
    "ds4",
    "tensorfold",
    "exllamav3",
    "pytorch-server",
    "gr8",
    "tessera",
    "qwengb10",
    "flare",
    "dsgb10",
    "basalt",
    "kimi-fast",
    "ds41-fast",
    "aldrise",
    "spark-engine",
    "atlas",
    "nosia",
    "nemochonk-engine",
    "rexl3",
    "hibana",
    "janght-cuda",
    "diffusers",
    "comfyui",
    "pytorch-pipeline",
    "vllm-omni",
)

OPENAI_BUILTINS = {
    "vllm",
    "sglang",
    "tensorrt-llm",
    "llama-cpp",
    "ds4",
    "tensorfold",
    "exllamav3",
    "pytorch-server",
    "gr8",
    "tessera",
    "qwengb10",
    "flare",
    "dsgb10",
    "basalt",
    "kimi-fast",
    "ds41-fast",
    "aldrise",
    "spark-engine",
    "atlas",
    "nosia",
    "nemochonk-engine",
    "rexl3",
    "hibana",
    "janght-cuda",
}
ENTRYPOINTS = {
    "vllm": ["/opt/vonk/bin/vllm", "serve", "/models"],
    "sglang": ["/opt/vonk/bin/sglang-serve", "serve", "/models"],
    "tensorrt-llm": ["/opt/vonk/bin/trtllm-serve", "serve", "/models"],
    "llama-cpp": ["/opt/vonk/bin/llama-server", "/models"],
    "ds4": ["/opt/vonk/bin/ds4-serve", "/models"],
    "tensorfold": ["/opt/vonk/bin/tensorfold-serve"],
    "exllamav3": ["/opt/vonk/bin/exllamav3-serve"],
    "pytorch-server": ["/opt/vonk/bin/pytorch-server"],
    "gr8": ["/opt/vonk/bin/gr8-serve"],
    "tessera": ["/opt/vonk/bin/tessera-serve"],
    "qwengb10": ["/opt/vonk/bin/qwengb10-serve"],
    "flare": ["/opt/vonk/bin/flare-serve"],
    "dsgb10": ["/opt/vonk/bin/dsgb10-serve"],
    "basalt": ["/opt/vonk/bin/basalt-serve"],
    "kimi-fast": ["/opt/vonk/bin/kimi-fast-serve"],
    "ds41-fast": ["/opt/vonk/bin/ds41-fast-serve"],
    "aldrise": ["/opt/vonk/bin/aldrise-serve"],
    "spark-engine": ["/opt/vonk/bin/spark-engine-serve"],
    "atlas": ["/opt/vonk/bin/atlas-serve"],
    "nosia": ["/opt/vonk/bin/nosia-serve"],
    "nemochonk-engine": ["/opt/vonk/bin/nemochonk-serve"],
    "rexl3": ["/opt/vonk/bin/rexl3-serve"],
    "hibana": ["/opt/vonk/bin/hibana-serve"],
    "janght-cuda": ["/opt/vonk/bin/janght-serve"],
    "diffusers": ["/opt/vonk/bin/diffusers-job"],
    "comfyui": ["/opt/vonk/bin/comfyui-job"],
    "pytorch-pipeline": ["/opt/vonk/bin/pytorch-pipeline"],
    "vllm-omni": ["/opt/vonk/bin/vllm-omni-job"],
}
ARGS = {
    "vllm": [
        {"name": "max-model-len", "value": 32768},
        {"name": "tensor-parallel-size", "value": 1},
    ],
    "sglang": [
        {"name": "model-path", "value": "/models"},
        {"name": "context-length", "value": 32768},
        {"name": "tensor-parallel-size", "value": 1},
    ],
    "tensorrt-llm": [
        {"name": "backend", "value": "pytorch"},
        {"name": "max-batch-size", "value": 8},
        {"name": "max-num-tokens", "value": 4096},
        {"name": "max-seq-len", "value": 32768},
        {"name": "tp-size", "value": 1},
        {"name": "pp-size", "value": 1},
        {"name": "ep-size", "value": 1},
    ],
    "llama-cpp": [
        {"name": "model", "value": "/models/model.gguf"},
        {"name": "ctx-size", "value": 32768},
        {"name": "n-gpu-layers", "value": 999},
    ],
    "ds4": [
        {"name": "model", "value": "/models/target.gguf"},
        {"name": "draft-model", "value": "/models/drafter.gguf"},
        {"name": "ctx-size", "value": 32768},
    ],
    "tensorfold": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
        {"name": "parallel", "value": 5},
        {"name": "context", "value": 32768},
    ],
    "exllamav3": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
        {"name": "max-seq-len", "value": 32768},
    ],
    "pytorch-server": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
        {"name": "max-model-len", "value": 16384},
    ],
    "gr8": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
    ],
    "tessera": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8080},
    ],
    "qwengb10": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
    ],
    "flare": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
    ],
    "dsgb10": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
    ],
    "basalt": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
    ],
    "kimi-fast": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
    ],
    "ds41-fast": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
    ],
    "aldrise": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
        {"name": "max-ctx", "value": 32768},
        {"name": "max-batch", "value": 8},
    ],
    "spark-engine": [
        {"name": "mode", "value": "qwen"},
        {"name": "port", "value": 8888},
    ],
    "atlas": [
        {"name": "port", "value": 8000},
    ],
    "nosia": [
        {"name": "port", "value": 8000},
        {"name": "sessions", "value": 4},
    ],
    "nemochonk-engine": [
        {"name": "port", "value": 8000},
        {"name": "max-seq-len", "value": 4096},
        {"name": "slots", "value": 4},
    ],
    "rexl3": [
        {"name": "port", "value": 8000},
        {"name": "slots", "value": 4},
    ],
    "hibana": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
    ],
    "janght-cuda": [
        {"name": "host", "value": "0.0.0.0"},
        {"name": "port", "value": 8000},
    ],
    "diffusers": [
        {"name": "pipeline", "value": "text-to-image"},
        {"name": "output-mime", "value": "image/png"},
    ],
    "comfyui": [
        {"name": "workflow", "value": "/opt/vonk/source/workflows/image.json"},
        {"name": "workflow-sha256", "value": "e" * 64},
        {"name": "output-mime", "value": "image/png"},
    ],
    "pytorch-pipeline": [
        {"name": "entrypoint", "value": "/opt/vonk/source/pipelines/run.py"},
        {"name": "output-mime", "value": "model/gltf-binary"},
    ],
    "vllm-omni": [],
}


def _example(name: str) -> dict[str, Any]:
    return json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples", name)
        .read_text(encoding="utf-8")
    )


def test_every_registered_harness_produces_launch_authority() -> None:
    model = read_model(_example("model-definition.json"))
    for metadata in CANONICAL_HARNESSES:
        projection = _projection(metadata.slug, model=model)
        assert projection.command
        assert all(mount.read_only for mount in projection.model_mounts)


def test_every_distributed_harness_places_its_ranks() -> None:
    # Break caught: an engine declared distributed in its metadata (which the
    # recipe library validates against) that the compiler then refuses.
    for metadata in CANONICAL_HARNESSES:
        if "distributed" not in metadata.topology_modes:
            continue
        recipe = SimpleNamespace(
            runtime=SimpleNamespace(engine=metadata.slug),
            topology=SimpleNamespace(
                mode="distributed",
                node_count=2,
                parallelism=SimpleNamespace(tensor=2, pipeline=1, backend="mp"),
            ),
        )
        _distributed_args(cast(Any, recipe), [], role="worker", rank=1)


@pytest.mark.parametrize("slug", ["atlas", "basalt", "ds41-fast", "rexl3"])
def test_engine_serves_one_spark_or_several(slug: str) -> None:
    # Break caught: a solo recipe of the engine refused by the library validation
    # (topology mode is checked against this metadata).
    metadata = next(item for item in CANONICAL_HARNESSES if item.slug == slug)
    assert set(metadata.topology_modes) == {"single", "distributed"}


def test_nosia_serves_one_spark_only() -> None:
    # Break caught: a solo nosia recipe refused by the library validation
    # (topology mode is checked against this metadata).
    metadata = next(item for item in CANONICAL_HARNESSES if item.slug == "nosia")
    assert metadata.topology_modes == ("single",)


def test_hibana_serves_one_spark_only() -> None:
    # Break caught: a solo hibana recipe refused by the library validation
    # (topology mode is checked against this metadata).
    metadata = next(item for item in CANONICAL_HARNESSES if item.slug == "hibana")
    assert metadata.topology_modes == ("single",)


def test_vllm_omni_is_a_distributed_video_job_with_platform_owned_telemetry() -> None:
    # Break caught: the harness accepting a service interface or a single Spark,
    # or a job rank able to report usage stats from the host network.
    metadata = next(item for item in CANONICAL_HARNESSES if item.slug == "vllm-omni")
    assert metadata.adapters == ("video-job",)
    assert metadata.topology_modes == ("distributed",)
    assert ("VLLM_NO_USAGE_STATS", "1") in telemetry_contract("vllm-omni").environment
    assert dict(effective_environment("vllm-omni", ()))["VLLM_CACHE_ROOT"] == (
        "/outputs/cache/vllm"
    )


def test_invalid_metadata_cannot_replace_current_launch_authority() -> None:
    vllm = next(item for item in CANONICAL_HARNESSES if item.slug == "vllm")
    model = read_model(_example("model-definition.json"))
    before = _projection(vllm.slug, model=model)
    with pytest.raises(Exception) as _ending:
        type(vllm).model_validate({**vllm.model_dump(), "schema_version": 1})
    assert _projection(vllm.slug, model=model) == before


def test_platform_metadata_is_immutable_and_digest_bound() -> None:
    model = read_model(_example("model-definition.json"))
    for metadata in CANONICAL_HARNESSES:
        digest = metadata.content_sha256
        before = _projection(metadata.slug, model=model)
        with pytest.raises(Exception) as _ending:
            metadata.slug = "mutated"
        assert metadata.content_sha256 == digest
        assert _projection(metadata.slug, model=model) == before


@pytest.fixture(scope="module")
def model() -> ModelDefinition:
    return read_model(_example("model-definition.json"))


def _recipe(slug: str) -> dict[str, Any]:
    raw = _example(
        "recipe-source-build.json" if slug in OPENAI_BUILTINS else "recipe-job.json"
    )
    raw["runtime"]["engine"] = slug
    raw["runtime"]["entrypoint"] = copy.deepcopy(ENTRYPOINTS[slug])
    raw["runtime"]["arguments"] = copy.deepcopy(ARGS[slug])
    if slug in OPENAI_BUILTINS:
        raw["interfaces"] = [
            {
                "adapter": "openai",
                "port": 8000,
                "model_aliases": ["synthetic-tiny"],
                "health_path": "/v1/models",
            }
        ]
        raw["validation"]["serving"]["interface"] = "openai"
    else:
        adapter = "mesh-job" if slug == "pytorch-pipeline" else "image-job"
        raw["interfaces"][0]["adapter"] = adapter
        raw["validation"]["serving"]["interface"] = adapter
        raw["validation"]["serving"]["checks"][0]["kind"] = f"{adapter}.output"
    return raw


_BUILT_IMAGE = {
    "image_reference": "localhost/vonk/build@sha256:" + "a" * 64,
    "image_digest": "a" * 64,
    "paths": ["context.tar", "Dockerfile", "blank"],
}


def _projection(
    slug: str,
    *,
    recipe: dict[str, Any] | None = None,
    model: ModelDefinition,
    package_handle: object = _BUILT_IMAGE,
    settings: dict[str, object] | None = None,
    role: str = "entrypoint",
    rank: int = 0,
):
    raw = recipe or _recipe(slug)
    selected = read_recipe(raw)
    models = {document_sha256(_example("model-definition.json")): model}
    compile_runtime_spec(
        selected,
        models=models,
        recipe_digest=document_sha256(raw),
        package_handle=package_handle,
        parameters=settings,  # type: ignore[arg-type]
        role=role,
        rank=rank,
    )
    projection, _artifacts, _digest = compile_canonical_harness(
        selected,
        models,
        package_handle,
        role=role,
        rank=rank,
        settings=settings,
    )
    return projection


@pytest.mark.parametrize("slug", BUILTINS)
def test_builtin_harness_compiles_shell_free_secure_projection(
    slug: str, model: ModelDefinition
) -> None:
    projection = _projection(slug, model=model)

    assert projection.command
    assert projection.command[0].startswith("/opt/vonk/bin/") or projection.command[
        0
    ].startswith("/usr/local/bin/")
    assert not any(
        value in {"sh", "bash", "/bin/sh", "/bin/bash", "-c"}
        for value in projection.command
    )
    assert projection.contract_version == 1
    assert projection.network_mode == "none"
    assert projection.user == "10001:10001"
    assert projection.telemetry == telemetry_contract(slug)
    assert projection.writable_paths == writable_paths(slug)
    assert all(mount.read_only for mount in projection.model_mounts)


@pytest.mark.parametrize("slug", BUILTINS)
def test_builtin_harness_compiles_the_declared_model_and_output_mounts(
    slug: str, model: ModelDefinition
) -> None:
    projection = _projection(slug, model=model)

    assert projection.model_mounts
    assert projection.model_mounts[0].target == "/models"
    assert projection.output_mount.source == "/run/vonk/outputs"
    assert projection.output_mount.target == "/outputs"
    assert projection.output_mount.read_only is False
    assert projection.output_mount.isolated is True


def test_builtin_harness_executes_a_valid_short_entrypoint_as_authored(
    model: ModelDefinition,
) -> None:
    raw = _recipe("vllm")
    raw["runtime"]["entrypoint"] = ["vllm", "serve", "/models"]
    projection = _projection("vllm", recipe=raw, model=model)

    assert projection.command[0] == "vllm"


def test_vllm_preserves_opaque_engine_options(model: ModelDefinition) -> None:
    raw = _recipe("vllm")
    raw["runtime"]["arguments"].extend(
        [
            {"name": "future-engine-option", "value": "preserve-me"},
            {"name": "structured-option", "value": '{"enabled":true}'},
        ]
    )
    projection = _projection("vllm", recipe=raw, model=model)

    assert "--future-engine-option" in projection.command
    index = projection.command.index("--future-engine-option")
    assert projection.command[index + 1] == "preserve-me"
    assert "--structured-option" in projection.command


def test_canonical_harness_preserves_value_bearing_arguments(
    model: ModelDefinition,
) -> None:
    raw = _recipe("vllm")
    raw["runtime"]["arguments"] = [
        {"name": "device", "value": "--device=/dev/nvidia0"},
        {"name": "network", "value": "host"},
        {"name": "mount", "value": ""},
        {"name": "option", "value": "-c"},
    ]
    projection = _projection("vllm", recipe=raw, model=model)

    expected = (
        "--device",
        "--device=/dev/nvidia0",
        "--network",
        "host",
        "--mount",
        "",
        "--option",
        "-c",
    )
    start = projection.command.index("--device")
    assert projection.command[start : start + len(expected)] == expected


def _source_revision(model: ModelDefinition) -> str:
    assert isinstance(model.source, ModelSource)
    return model.source.revision


@pytest.mark.parametrize("slug", BUILTINS)
def test_builtin_harness_preserves_unknown_environment(
    slug: str, model: ModelDefinition
) -> None:
    raw = _recipe(slug)
    raw["runtime"]["environment"] = [
        {"name": "FUTURE_ENGINE_SETTING", "value": "preserve-me"}
    ]
    projection = _projection(slug, recipe=raw, model=model)

    assert ("FUTURE_ENGINE_SETTING", "preserve-me") in projection.environment
    assert projection.environment == (
        *effective_environment(slug, (("FUTURE_ENGINE_SETTING", "preserve-me"),)),
        (
            MODEL_REVISION_ENVIRONMENT_NAME,
            _source_revision(model),
        ),
    )


@pytest.mark.parametrize("unsafe", ["LD_PRELOAD", "PATH"])
def test_builtin_harness_rejects_unsafe_environment(
    unsafe: str, model: ModelDefinition
) -> None:
    raw = _recipe("vllm")
    raw["runtime"]["environment"] = [{"name": unsafe, "value": "/tmp/value"}]

    with pytest.raises(Exception) as _ending:
        _projection("vllm", recipe=raw, model=model)
    assert _projection("vllm", model=model).command


def test_vllm_injects_platform_owned_environment(model: ModelDefinition) -> None:
    projection = _projection("vllm", model=model)

    assert projection.environment == (
        *environment("vllm", ()),
        (MODEL_REVISION_ENVIRONMENT_NAME, _source_revision(model)),
    )
    assert ("XDG_CACHE_HOME", "/outputs/cache") in projection.environment
    assert ("VLLM_CACHE_ROOT", "/outputs/cache/vllm") in projection.environment


@pytest.mark.parametrize("slug", BUILTINS)
def test_builtin_harness_exports_the_primary_model_revision(
    slug: str, model: ModelDefinition
) -> None:
    rendered = dict(_projection(slug, model=model).environment)

    assert rendered[MODEL_REVISION_ENVIRONMENT_NAME] == _source_revision(model)


def test_recipe_explicit_model_revision_literal_stays_as_authored(
    model: ModelDefinition,
) -> None:
    for value in (_source_revision(model), "f" * 40):
        raw = _recipe("vllm")
        raw["runtime"]["environment"] = [
            {"name": MODEL_REVISION_ENVIRONMENT_NAME, "value": value}
        ]
        projection = _projection("vllm", recipe=raw, model=model)

        assert projection.environment == environment(
            "vllm", ((MODEL_REVISION_ENVIRONMENT_NAME, value),)
        )


def test_primary_model_revision_comes_from_the_first_selected_model(
    model: ModelDefinition,
) -> None:
    raw = _recipe("vllm")
    draft_raw = _example("model-definition.json")
    draft_raw["identity"]["slug"] = "synthetic-draft"
    draft_raw["source"]["revision"] = "f" * 40
    draft_digest = document_sha256(draft_raw)
    selection = copy.deepcopy(raw["models"][0])
    selection["id"] = "draft"
    selection["model"]["slug"] = "synthetic-draft"
    selection["model"]["content_sha256"] = draft_digest
    for item in selection["files"]:
        item["id"] = f"draft-{item['id']}"
        item["mount"]["target"] = "/models/draft"
    raw["models"].append(selection)
    models = {
        document_sha256(_example("model-definition.json")): model,
        draft_digest: read_model(draft_raw),
    }
    spec = compile_runtime_spec(
        read_recipe(raw),
        models=models,
        recipe_digest=document_sha256(raw),
        package_handle=_BUILT_IMAGE,
        role="entrypoint",
        rank=0,
    ).document()

    runtime = cast(dict[str, Any], spec["runtime"])
    rendered = {item["name"]: item["value"] for item in runtime["environment"]}
    assert rendered[MODEL_REVISION_ENVIRONMENT_NAME] == _source_revision(model)
    assert rendered[MODEL_REVISION_ENVIRONMENT_NAME] != "f" * 40


def test_release_sourced_primary_model_exports_its_content_identity() -> None:
    raw_model = _example("model-definition.json")
    raw_model["source"] = {
        "provider": "github-release",
        "repository": "https://github.com/vonk-forge/synthetic-tiny",
        "release_id": 42,
        "assets": [{"file_id": "weights", "asset_id": 99}],
    }
    model_digest = document_sha256(raw_model)
    raw = _recipe("vllm")
    raw["models"][0]["model"]["content_sha256"] = model_digest
    spec = compile_runtime_spec(
        read_recipe(raw),
        models={model_digest: read_model(raw_model)},
        recipe_digest=document_sha256(raw),
        package_handle=_BUILT_IMAGE,
        role="entrypoint",
        rank=0,
    ).document()

    runtime = cast(dict[str, Any], spec["runtime"])
    rendered = {item["name"]: item["value"] for item in runtime["environment"]}
    assert rendered[MODEL_REVISION_ENVIRONMENT_NAME] == model_digest


def test_vllm_renders_the_platform_media_download_maximum(
    model: ModelDefinition,
) -> None:
    rendered = dict(_projection("vllm", model=model).environment)

    assert rendered["VONK_MEDIA_URL_MAX_BYTES"] == "268435456"
    assert rendered["VLLM_MAX_MEDIA_DOWNLOAD_SIZE_MB"] == "256"
    assert rendered["VLLM_MAX_MEDIA_REQUEST_DOWNLOAD_SIZE_MB"] == "256"
    for kind in ("IMAGE", "VIDEO", "AUDIO"):
        assert rendered[f"SMG_{kind}_MAX_INPUT_BYTES"] == "268435456"


def test_other_engines_render_only_the_neutral_media_maximum(
    model: ModelDefinition,
) -> None:
    rendered = dict(_projection("llama-cpp", model=model).environment)

    assert rendered["VONK_MEDIA_URL_MAX_BYTES"] == "268435456"
    assert not [name for name in rendered if name.startswith(("VLLM_MAX_", "SMG_"))]


def test_sglang_metrics_flag_is_injected_once(model: ModelDefinition) -> None:
    injected = _projection("sglang", model=model).command
    assert injected.count("--enable-metrics") == 1

    raw = _recipe("sglang")
    raw["runtime"]["arguments"].append({"name": "enable-metrics", "value": True})
    authored = _projection("sglang", recipe=raw, model=model).command
    assert authored.count("--enable-metrics") == 1


def test_sglang_creator_launcher_gets_no_metrics_flag(model: ModelDefinition) -> None:
    # No --model-path: the creator's launcher builds the SGLang argv itself.
    raw = _recipe("sglang")
    raw["runtime"]["arguments"] = [
        item for item in raw["runtime"]["arguments"] if item["name"] != "model-path"
    ]
    assert (
        "--enable-metrics" not in _projection("sglang", recipe=raw, model=model).command
    )


def test_llama_cpp_metrics_switch_is_platform_owned(model: ModelDefinition) -> None:
    projection = _projection("llama-cpp", model=model)
    assert ("LLAMA_ARG_ENDPOINT_METRICS", "1") in projection.environment

    raw = _recipe("llama-cpp")
    raw["runtime"]["environment"] = [
        {"name": "LLAMA_ARG_ENDPOINT_METRICS", "value": "0"}
    ]
    with pytest.raises(RecipeRuntimeSpecError, match="platform-owned"):
        _projection("llama-cpp", recipe=raw, model=model)


@pytest.mark.parametrize("slug", BUILTINS)
def test_builtin_harness_rejects_shell_entrypoint(
    slug: str, model: ModelDefinition
) -> None:
    raw = _recipe(slug)
    raw["runtime"]["entrypoint"] = ["bash", "-c", "run"]

    with pytest.raises(Exception) as _ending:
        _projection(slug, recipe=raw, model=model)
    assert _projection(slug, model=model).command


def test_artifact_harness_projects_an_isolated_read_only_input(
    model: ModelDefinition,
) -> None:
    raw = _recipe("diffusers")
    raw["interfaces"][0]["input"] = {
        "required": True,
        "media_types": ["image/png"],
        "max_bytes": 32 * 1024 * 1024,
    }
    recipe = raw
    projection = _projection("diffusers", recipe=recipe, model=model)

    assert projection.input_mount is not None
    assert projection.input_mount.source == "/run/vonk/inputs"
    assert projection.input_mount.target == "/inputs"
    assert projection.input_mount.read_only is True
    assert projection.input_mount.isolated is True


def test_job_media_contract_is_bound_to_the_canonical_interface(
    model: ModelDefinition,
) -> None:
    raw = _recipe("diffusers")
    raw["interfaces"][0]["output"]["slots"][0]["media_types"] = ["image/png"]
    raw["runtime"]["arguments"].append({"name": "output-mime", "value": "image/png"})
    recipe = raw
    projection = _projection("diffusers", recipe=recipe, model=model)

    assert "--output-mime" in projection.command
    assert (
        projection.command[projection.command.index("--output-mime") + 1] == "image/png"
    )


def test_parameter_substitution_uses_declared_typed_bounds(
    model: ModelDefinition,
) -> None:
    raw = _recipe("vllm")
    raw["runtime"]["arguments"] = [
        {"name": "max-model-len", "setting": "max_model_len"}
    ]
    raw["settings"]["knobs"]["max_model_len"] = {
        "value": 32768,
        "change_effect": "restart",
    }
    recipe = raw

    projection = _projection(
        "vllm", recipe=recipe, model=model, settings={"max_model_len": 65536}
    )
    index = projection.command.index("--max-model-len")
    assert projection.command[index + 1] == "65536"

    with pytest.raises(Exception) as _ending:
        _projection("vllm", recipe=recipe, model=model, settings={"unknown": 0})


def test_source_build_requires_and_binds_exact_receipt(model: ModelDefinition) -> None:
    recipe = _example("recipe-source-build.json")

    with pytest.raises(Exception) as _ending:
        _projection("vllm", recipe=recipe, model=model, package_handle=None)

    digest = "a" * 64
    projection = _projection(
        "vllm",
        recipe=recipe,
        model=model,
        package_handle={
            "image_reference": f"localhost/vonk/build@sha256:{digest}",
            "image_digest": digest,
            "paths": ["context.tar", "Dockerfile"],
        },
    )
    assert projection.image == f"localhost/vonk/build@sha256:{digest}"


def test_current_compiler_rejects_missing_source_bundle_members(
    model: ModelDefinition,
) -> None:
    recipe = _example("recipe-source-build.json")
    digest = "a" * 64

    with pytest.raises(Exception) as _ending:
        _projection(
            "vllm",
            recipe=recipe,
            model=model,
            package_handle={
                "image_reference": f"localhost/vonk/build@sha256:{digest}",
                "image_digest": digest,
                "paths": ["context.tar"],
            },
        )


def test_distributed_sglang_compiles_rank_specific_launch(
    model: ModelDefinition,
) -> None:
    raw = _recipe("sglang")
    endpoint = copy.deepcopy(raw["topology"]["roles"][0])
    worker = copy.deepcopy(endpoint)
    worker.update({"name": "worker", "endpoint_owner": False})
    raw["topology"].update(
        {
            "node_count": 2,
            "roles": [endpoint, worker],
            "parallelism": {
                "tensor": 2,
                "pipeline": 1,
                "data": 1,
                "backend": "native",
            },
            "start_order": ["entrypoint", "worker"],
        }
    )
    raw["runtime"]["arguments"][2]["value"] = 2
    raw["models"][0]["files"][0]["roles"] = ["entrypoint", "worker"]
    recipe = raw
    projection = _projection(
        "sglang", recipe=recipe, model=model, role="worker", rank=1
    )

    assert "--nnodes" in projection.command
    assert projection.command[projection.command.index("--nnodes") + 1] == "2"
    assert projection.command[projection.command.index("--node-rank") + 1] == "1"


def _two_selection_recipe(second_path: str):
    # Two selections of distinct models mounted at the same target, as a creator
    # README that adds extra shards to a checkpoint directory instructs.
    first_raw = _example("model-definition.json")
    second_raw = copy.deepcopy(first_raw)
    second_raw["identity"]["slug"] = "synthetic-tiny-extra"
    second_raw["files"][0]["path"] = second_path
    recipe_raw = _recipe("vllm")
    first_selection = recipe_raw["models"][0]
    second_selection = copy.deepcopy(first_selection)
    second_selection["id"] = "extra"
    second_selection["files"][0]["id"] = "extra-weights"
    second_selection["model"] = {
        "kind": "model",
        "publisher": "vonk-forge",
        "slug": "synthetic-tiny-extra",
        "content_sha256": document_sha256(second_raw),
    }
    recipe_raw["models"] = [first_selection, second_selection]
    models = {document_sha256(raw): read_model(raw) for raw in (first_raw, second_raw)}
    return read_recipe(recipe_raw), models


def _compile_two_selections(second_path: str):
    recipe, models = _two_selection_recipe(second_path)
    return compile_canonical_harness(
        recipe, models, _BUILT_IMAGE, role="entrypoint", rank=0, settings=None
    )


def test_selections_may_share_a_mount_target_when_their_files_differ() -> None:
    # Break caught: refusing a shared target although every file is bind-mounted
    # per file, or splitting the directory mount per selection.
    projection, artifacts, _digest = _compile_two_selections("extra.safetensors")
    assert [(m.source, m.target) for m in projection.model_mounts] == [
        ("/run/vonk/models/primary", "/models")
    ]
    assert {artifact.selection_id for artifact in artifacts} == {"primary", "extra"}


def test_selections_colliding_on_one_mounted_path_are_refused() -> None:
    # Break caught: two files silently overlaying the same path at one target.
    with pytest.raises(HarnessCompileError, match="collide"):
        _compile_two_selections("model.safetensors")

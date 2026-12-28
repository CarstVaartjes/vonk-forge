"""Focused checks for the canonical RecipeDefinition compiler seam."""

from __future__ import annotations

import copy
import json
from importlib.resources import files

import pytest
from vonk_forge_contracts import document_sha256, read_model, read_recipe

from vonk_control.recipe_operations.runtime_specs import (
    RecipeRuntimeSpecError,
    compile_runtime_spec,
)


def _example(name: str) -> dict[str, object]:
    return json.loads(
        files("vonk_forge_contracts")
        .joinpath("examples", name)
        .read_text(encoding="utf-8")
    )


def _json_object(value: object) -> dict[str, object]:
    """Narrow decoded JSON to a JSON object; a wrong shape fails the test."""

    assert isinstance(value, dict)
    return value


def _json_array(value: object) -> list[object]:
    """Narrow decoded JSON to a JSON array; a wrong shape fails the test."""

    assert isinstance(value, list)
    return value


def _json_text(value: object) -> str:
    """Narrow decoded JSON to a string; a wrong shape fails the test."""

    assert isinstance(value, str)
    return value


def _model() -> dict[str, object]:
    return _example("model-definition.json")


def _recipe(
    name: str = "recipe-source-build.json",
    *,
    engine: str = "vllm",
    entrypoint: list[str] | None = None,
) -> dict[str, object]:
    raw = _example(name)
    runtime = _json_object(raw["runtime"])
    runtime["engine"] = engine
    runtime["entrypoint"] = entrypoint or ["/opt/vonk/bin/vllm", "serve", "/models"]
    return raw


def _source_package(digest: str = "d" * 64) -> dict[str, object]:
    return {
        "image_reference": f"localhost/vonk/recipe-build@sha256:{digest}",
        "image_digest": digest,
        "paths": ["context.tar", "Dockerfile", "blank"],
    }


def _compile(
    recipe: dict[str, object],
    *,
    model: dict[str, object] | None = None,
    package_handle: object = _source_package(),
    role: str = "entrypoint",
    rank: int = 0,
) -> dict[str, object]:
    """Compile published raw documents the way the Controller reads them."""

    model_document = model if model is not None else _model()
    return compile_runtime_spec(
        read_recipe(recipe),
        models={document_sha256(model_document): read_model(model_document)},
        recipe_digest=document_sha256(recipe),
        package_handle=package_handle,
        role=role,
        rank=rank,
    ).document()


def _distributed_sglang_recipe() -> dict[str, object]:
    raw = _example("recipe-source-build.json")
    runtime = _json_object(raw["runtime"])
    runtime["engine"] = "sglang"
    runtime["entrypoint"] = ["/opt/vonk/bin/sglang-serve"]
    runtime["arguments"] = [{"name": "model-path", "value": "/models"}]
    model_entry = _json_object(_json_array(raw["models"])[0])
    _json_object(_json_array(model_entry["files"])[0])["roles"] = [
        "entrypoint",
        "worker",
    ]
    topology = _json_object(raw["topology"])
    endpoint_role = copy.deepcopy(_json_object(_json_array(topology["roles"])[0]))
    worker_role = copy.deepcopy(endpoint_role)
    worker_role.update({"name": "worker", "endpoint_owner": False})
    topology.update(
        {
            "name": "dual-sglang",
            "node_count": 2,
            "roles": [endpoint_role, worker_role],
            "parallelism": {
                "tensor": 2,
                "pipeline": 1,
                "data": 1,
                "backend": "native",
            },
            "start_order": ["entrypoint", "worker"],
        }
    )
    return raw


def _distributed_tensorfold_recipe() -> dict[str, object]:
    raw = _distributed_sglang_recipe()
    runtime = _json_object(raw["runtime"])
    runtime["engine"] = "tensorfold"
    runtime["entrypoint"] = ["/opt/vonk/bin/tensorfold-serve"]
    runtime["arguments"] = [{"name": "name", "value": "synthetic-tiny"}]
    topology = _json_object(raw["topology"])
    topology.update(
        {"name": "dual-tensorfold", "start_order": ["worker", "entrypoint"]}
    )
    return raw


@pytest.mark.parametrize(
    ("engine", "wrapper", "arguments"),
    [
        ("gr8", "gr8-serve", [{"name": "name", "value": "synthetic-tiny"}]),
        ("ds4", "ds4-serve", [{"name": "ctx", "value": 32768}]),
    ],
)
def test_distributed_environment_placed_engine_compiles_the_wrapper_arguments_only(
    engine: str, wrapper: str, arguments: list[dict[str, object]]
) -> None:
    recipe = _distributed_tensorfold_recipe()
    runtime = _json_object(recipe["runtime"])
    runtime["engine"] = engine
    runtime["entrypoint"] = [f"/opt/vonk/bin/{wrapper}"]
    runtime["arguments"] = arguments
    entrypoint = _compile(recipe)
    worker = _compile(recipe, role="worker", rank=1)

    commands = [
        _json_array(_json_object(spec["runtime"])["entrypoint"])
        for spec in (entrypoint, worker)
    ]
    assert commands[0] == commands[1]
    assert not {
        "--headless",
        "--rank",
        "--node-rank",
        "--tp",
        "--role",
        "--tensor-parallel",
        "--coordinator",
    } & set(commands[0])


def _option_value(command: list[object], name: str) -> object:
    return command[command.index(name) + 1]


def test_runtime_spec_gives_each_distributed_tensorfold_rank_its_rendezvous() -> None:
    recipe = _distributed_tensorfold_recipe()
    entrypoint = _compile(recipe)
    worker = _compile(recipe, role="worker", rank=1)

    entry_command = _json_array(_json_object(entrypoint["runtime"])["entrypoint"])
    worker_command = _json_array(_json_object(worker["runtime"])["entrypoint"])
    for rank, command in ((0, entry_command), (1, worker_command)):
        assert _option_value(command, "--tp") == "2"
        assert _option_value(command, "--rank") == str(rank)
        assert _option_value(command, "--master") == "VONK_MASTER_ADDR"
        assert _option_value(command, "--master-port") == "VONK_MASTER_PORT"
    assert _json_object(entrypoint["runtime"])["placement_environment"] == {
        "local_address": "VONK_LOCAL_ADDR",
        "master_address": "VONK_MASTER_ADDR",
        "master_port": "VONK_MASTER_PORT",
    }
    assert _json_object(entrypoint["topology"])["node_count"] == 2


def test_distributed_tensorfold_keeps_an_option_the_recipe_already_sets() -> None:
    recipe = _distributed_tensorfold_recipe()
    _json_array(_json_object(recipe["runtime"])["arguments"]).append(
        {"name": "tp", "value": 2}
    )
    command = _json_array(_json_object(_compile(recipe)["runtime"])["entrypoint"])

    assert command.count("--tp") == 1


@pytest.mark.parametrize("rank", [0, 1])
def test_a_two_spark_engine_is_compiled_to_serve_on_the_firewall_authorised_port(
    rank: int,
) -> None:
    # The declared port is the engine's own default; a host-networked rank has
    # no Docker publication to map it, and the Spark firewall refuses any other
    # host endpoint port at launch.
    recipe = _distributed_sglang_recipe()
    _json_object(_json_array(recipe["interfaces"])[0])["port"] = 30000
    role = "entrypoint" if rank == 0 else "worker"
    spec = _compile(recipe, role=role, rank=rank)

    command = _json_array(_json_object(spec["runtime"])["entrypoint"])
    assert _option_value(command, "--port") == "8888"
    assert _json_object(spec["endpoint"])["port"] == 8888


def test_a_two_spark_engine_command_that_names_the_declared_port_is_moved_too() -> None:
    recipe = _distributed_sglang_recipe()
    _json_object(_json_array(recipe["interfaces"])[0])["port"] = 30000
    _json_array(_json_object(recipe["runtime"])["arguments"]).append(
        {"name": "port", "value": 30000}
    )
    spec = _compile(recipe)

    command = _json_array(_json_object(spec["runtime"])["entrypoint"])
    assert command.count("--port") == 1
    assert _option_value(command, "--port") == "8888"


def test_a_single_spark_engine_keeps_the_declared_port() -> None:
    recipe = _recipe()
    _json_object(_json_array(recipe["interfaces"])[0])["port"] = 30000
    spec = _compile(recipe)

    command = _json_array(_json_object(spec["runtime"])["entrypoint"])
    assert _option_value(command, "--port") == "30000"
    assert _json_object(spec["endpoint"])["port"] == 30000


def test_single_node_tensorfold_gets_no_rendezvous_options() -> None:
    recipe = _recipe(engine="tensorfold", entrypoint=["/opt/vonk/bin/tensorfold-serve"])
    command = _json_array(_json_object(_compile(recipe)["runtime"])["entrypoint"])

    assert not {"--tp", "--rank", "--master", "--master-port"} & set(command)


def _multi_artifact_inputs() -> tuple[dict[str, object], dict[str, object]]:
    raw = _example("recipe-source-build.json")
    model_raw = _example("model-definition.json")
    draft = copy.deepcopy(_json_object(_json_array(model_raw["files"])[0]))
    draft.update({"id": "draft", "path": "draft.safetensors", "sha256": "b" * 64})
    _json_array(model_raw["files"]).append(draft)
    model_entry = _json_object(_json_array(raw["models"])[0])
    _json_object(model_entry["model"])["content_sha256"] = document_sha256(model_raw)
    files = _json_array(model_entry["files"])
    _json_object(_json_object(files[0])["mount"])["target"] = "/models/target"
    files.append(
        {
            "id": "draft",
            "file_id": "draft",
            "roles": ["entrypoint"],
            "mount": {"target": "/models/draft"},
        }
    )
    runtime = _json_object(raw["runtime"])
    runtime["entrypoint"] = ["/opt/vonk/bin/vllm", "serve", "/models/target"]
    _json_array(runtime["arguments"]).append(
        {
            "name": "speculative-config",
            "value": '{"method":"draft_model","model":"/models/draft"}',
        }
    )
    return raw, model_raw


def test_runtime_spec_preserves_digest_bound_snapshot_selection() -> None:
    recipe = _recipe("recipe-source-build.json")
    model = _model()
    digest = "d" * 64
    spec = _compile(recipe, model=model, package_handle=_source_package(digest))

    artifact = _json_object(_json_array(spec["artifacts"])[0])
    assert (
        _json_object(spec["runtime"])["image"]
        == f"localhost/vonk/recipe-build@sha256:{digest}"
    )
    assert artifact["path"] == "model.safetensors"
    assert _json_object(artifact["model"])["content_sha256"] == document_sha256(model)
    assert artifact["mount"] == {
        "source": "/run/vonk/models/primary/weights",
        "target": "/models",
    }


def test_runtime_spec_exports_the_primary_model_revision() -> None:
    recipe = _recipe("recipe-source-build.json")
    model = _model()
    spec = _compile(recipe, model=model)
    runtime = _json_object(spec["runtime"])
    values = {
        _json_object(item)["name"]: _json_object(item)["value"]
        for item in _json_array(runtime["environment"])
    }

    source = _json_object(model["source"])
    assert values["VONK_MODEL_REVISION"] == source["revision"]


def test_runtime_spec_writable_paths_ignore_recipe_metadata_identity() -> None:
    raw = _example("recipe-source-build.json")
    raw["identity"] = {"publisher": "anemll", "slug": "anemll-vllm-mia"}
    spec = _compile(raw)
    runtime = _json_object(spec["runtime"])
    values = {
        _json_object(item)["name"]: _json_object(item)["value"]
        for item in _json_array(runtime["environment"])
    }

    assert values["VLLM_CACHE_ROOT"] == "/outputs/cache/vllm"
    assert values["XDG_CACHE_HOME"] == "/outputs/cache"
    assert values["TMPDIR"] == "/outputs/tmp"
    assert any(
        _json_object(item)["path"] == "/outputs/cache/vllm"
        for item in _json_array(runtime["writable_paths"])
    )


def test_runtime_spec_is_compiled_from_the_trusted_builtin_projection() -> None:
    spec = _compile(_recipe())
    runtime = _json_object(spec["runtime"])

    assert set(spec) == {
        "identity",
        "model_dependencies",
        "runtime",
        "artifacts",
        "endpoint",
        "security",
        "lifecycle",
        "topology",
    }
    assert _json_text(runtime["image"]).endswith("@sha256:" + "d" * 64)
    assert _json_array(runtime["entrypoint"])[-4:] == [
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
    ]
    assert _json_array(runtime["environment"])[1:4] == [
        {"name": "XDG_CACHE_HOME", "value": "/outputs/cache"},
        {"name": "XDG_CONFIG_HOME", "value": "/outputs/cache/config"},
        {"name": "TMPDIR", "value": "/outputs/tmp"},
    ]
    assert spec["security"] == {
        "gpu": True,
        "user": "10001:10001",
        "network_mode": "none",
        "mounts": [
            {"source": "/run/vonk/models/primary", "target": "/models"},
            {"source": "/run/vonk/outputs", "target": "/outputs"},
        ],
    }
    assert spec["endpoint"] == {
        "port": 8000,
        "model_aliases": ["synthetic-tiny"],
        "health_path": "/v1/models",
    }


def test_runtime_spec_projects_deepseek_r1_parser_into_agent_argv() -> None:
    raw = _example("recipe-source-build.json")
    _json_array(_json_object(raw["runtime"])["arguments"]).append(
        {"name": "reasoning-parser", "value": "deepseek_r1"}
    )
    spec = _compile(raw)
    command = _json_array(_json_object(spec["runtime"])["entrypoint"])

    parser = command.index("--reasoning-parser")
    assert command[parser + 1] == "deepseek_r1"


def test_runtime_spec_projects_distributed_sglang_placement_authority() -> None:
    recipe = _distributed_sglang_recipe()
    entrypoint = _compile(recipe)
    worker = _compile(recipe, role="worker", rank=1)
    entry_runtime = _json_object(entrypoint["runtime"])
    worker_runtime = _json_object(worker["runtime"])

    assert entry_runtime["placement_environment"] == {
        "local_address": "VONK_LOCAL_ADDR",
        "master_address": "VONK_MASTER_ADDR",
        "master_port": "VONK_MASTER_PORT",
    }
    entry_command = _json_array(entry_runtime["entrypoint"])
    worker_command = _json_array(worker_runtime["entrypoint"])
    assert entry_command[entry_command.index("--node-rank") + 1] == "0"
    assert worker_command[worker_command.index("--node-rank") + 1] == "1"
    assert (
        entry_command[entry_command.index("--dist-init-addr") + 1]
        == "VONK_MASTER_ADDR:VONK_MASTER_PORT"
    )
    assert entrypoint["topology"] == {
        "name": "dual-sglang",
        "node_count": 2,
        "rank": 0,
        "role": "entrypoint",
    }
    assert _json_array(_json_object(entrypoint["security"])["mounts"])[-1] == {
        "source": "/run/vonk/outputs",
        "target": "/outputs",
    }


def test_runtime_spec_compiles_one_shot_artifact_job_authority() -> None:
    recipe = _recipe(
        "recipe-job.json",
        engine="diffusers",
        entrypoint=["/opt/vonk/bin/diffusers-job"],
    )
    spec = _compile(recipe)
    runtime = _json_object(spec["runtime"])
    security = _json_object(spec["security"])

    assert "endpoint" not in spec
    assert spec["job"] == {
        "interface": "image-job",
        "input": None,
        "timeout_seconds": 3600,
    }
    assert _json_array(security["mounts"]) == [
        {"source": "/run/vonk/models/primary", "target": "/models"},
        {"source": "/run/vonk/outputs", "target": "/outputs"},
        {"source": "/run/vonk/inputs", "target": "/inputs"},
    ]
    assert _json_array(runtime["entrypoint"])[-2:] == ["--output-dir", "/outputs"]


def test_runtime_spec_binds_exact_auxiliary_model_versions() -> None:
    package = {
        **_source_package(),
        "artifact_inputs": [{"selection_id": "primary", "artifact_key": "weights"}],
    }
    model = _model()
    spec = _compile(_recipe(), model=model, package_handle=package)

    assert spec["model_dependencies"] == [
        {
            "selection_id": "primary",
            "publisher": "vonk-forge",
            "slug": "synthetic-tiny-fp16",
            "content_sha256": document_sha256(model),
            "artifact_key": "weights",
        }
    ]


def test_runtime_spec_preserves_exact_multi_artifact_targets_and_vllm_primary() -> None:
    recipe, model = _multi_artifact_inputs()
    spec = _compile(recipe, model=model)

    command = _json_array(_json_object(spec["runtime"])["entrypoint"])
    assert command[2] == "/models/target"
    assert (
        command[command.index("--speculative-config") + 1]
        == '{"method":"draft_model","model":"/models/draft"}'
    )
    assert [
        _json_object(_json_object(artifact)["mount"])["target"]
        for artifact in _json_array(spec["artifacts"])
    ] == [
        "/models/target",
        "/models/draft",
    ]
    assert _json_array(_json_object(spec["security"])["mounts"])[0] == {
        "source": "/run/vonk/models/primary",
        "target": "/models/target",
    }


def test_runtime_spec_rejects_recipe_authored_shell_authority() -> None:
    raw = _example("recipe-source-build.json")
    _json_object(raw["runtime"])["entrypoint"] = ["/bin/sh", "-c", "touch /tmp/owned"]
    with pytest.raises(RecipeRuntimeSpecError):
        _compile(raw)
    clean = _compile(_recipe())
    assert "/bin/sh" not in _json_array(_json_object(clean["runtime"])["entrypoint"])


def test_runtime_spec_rejects_a_role_that_does_not_bind_the_exact_rank() -> None:
    with pytest.raises(RecipeRuntimeSpecError):
        _compile(_recipe(), role="worker", rank=0)
    assert _compile(_recipe())

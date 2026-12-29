"""Canonical RecipeDefinition to harness projection compiler.

This module is the platform seam for the public v2 contracts.  It accepts only
validated RecipeDefinition/ModelDefinition projections and a package handle;
image, cache, security and mount policy are derived here rather than authored
in recipe documents.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from math import isfinite
from pathlib import Path

from pydantic import TypeAdapter, ValidationError
from vonk_forge_contracts import ModelDefinition, RecipeDefinition
from vonk_forge_contracts.model import GitHubReleaseSource
from vonk_forge_contracts.recipe import MAX_RUNTIME_ARGV_TOKEN_BYTES
from vonk_forge_contracts.resolver import (
    ContractResolutionError,
    validate_recipe_models,
)

from vonk_agent_protocol.compiled_execution_plan import (
    CompiledArgv,
    CompiledEnvironment,
)
from vonk_agent_protocol.document_limits import MAX_ARGV_BYTES
from vonk_agent_protocol.identifiers import is_digest
from vonk_agent_protocol.telemetry import EngineFormat
from vonk_control.harnesses.canonical_metadata import (
    CANONICAL_HARNESSES,
    canonical_harness,
)
from vonk_control.harnesses.common import validate_projection
from vonk_control.harnesses.contracts import (
    HarnessBinding,
    HarnessMount,
    HarnessProjection,
)
from vonk_control.harnesses.errors import HarnessCompileError
from vonk_control.platform_ports import rebind_port_argument, serving_port
from vonk_control.runtime.spec_contract import (
    SpecArtifact,
    SpecModelIdentity,
    SpecModelMount,
)
from vonk_control.runtime.writable_paths import (
    MODEL_REVISION_ENVIRONMENT_NAME,
    PLATFORM_OWNED_ENVIRONMENT_NAMES,
    RUNTIME_REQUIREMENT_DECLARATION,
    RuntimeWritablePath,
    effective_environment,
    resolve_requirements,
    split_requirements,
    telemetry_contract,
    validate_paths,
    writable_paths,
)

_BUILTINS = frozenset(metadata.slug for metadata in CANONICAL_HARNESSES)
_JOB_INTERFACES = frozenset(
    {"image-job", "audio-job", "video-job", "mesh-job", "artifact-job"}
)
# The compiled argv total budget, derived from the canonical host-runtime
# request ceiling rather than restated as 1 MiB.
_MAX_ARGV_BYTES = MAX_ARGV_BYTES
# Engine variables such as Ray's RAY_memory_usage_threshold are case-sensitive,
# so only the first character is held to upper case.
_SAFE_ENV_NAME = re.compile(r"^[A-Z][A-Za-z0-9_]{0,127}$")
# The agent launch plan's own argv and environment rules, so the recipe edge
# refuses exactly what the compiled plan would refuse at install time.
_WIRE_ARGV: TypeAdapter[list[str]] = TypeAdapter(CompiledArgv)
_WIRE_ENVIRONMENT: TypeAdapter[CompiledEnvironment] = TypeAdapter(CompiledEnvironment)


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def _scalar(value: object, label: str) -> str:
    if type(value) is bool:
        rendered = "true" if value else "false"
    elif type(value) in (str, int, float):
        if type(value) is float and not isfinite(value):
            raise HarnessCompileError(f"{label} is not finite")
        rendered = str(value)
    elif isinstance(value, (list, dict)):
        try:
            rendered = json.dumps(
                value,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            )
        except (TypeError, ValueError) as error:
            raise HarnessCompileError(f"{label} is not JSON serializable") from error
    else:
        raise HarnessCompileError(f"{label} has an unsupported value type")
    if (
        len(rendered.encode("utf-8")) > MAX_RUNTIME_ARGV_TOKEN_BYTES
        or "\x00" in rendered
    ):
        raise HarnessCompileError(f"{label} exceeds the bounded argv value contract")
    return rendered


def _validate_argv_size(command: Sequence[str]) -> None:
    total = 0
    for item in command:
        if (
            type(item) is not str
            or len(item.encode("utf-8")) > MAX_RUNTIME_ARGV_TOKEN_BYTES
            or "\x00" in item
        ):
            raise HarnessCompileError("compiled harness argv token exceeds its bound")
        total += len(item.encode("utf-8"))
    if total > _MAX_ARGV_BYTES:
        raise HarnessCompileError("compiled harness argv exceeds its total bound")


def _package_value(package: object, *names: str) -> object:
    if package is None:
        return None
    if isinstance(package, Mapping):
        for name in names:
            if name in package:
                return package[name]
    for name in names:
        value = getattr(package, name, None)
        if value is not None:
            return value
    return None


def _image(package: object) -> tuple[str, str]:
    digest = _package_value(package, "image_digest", "built_image_digest", "digest")
    if type(digest) is str and digest.startswith("sha256:"):
        digest = digest[7:]
    if type(digest) is not str or not is_digest(digest):
        raise HarnessCompileError(
            "source-build recipe requires an exact built image receipt"
        )
    reference = _package_value(package, "image_reference", "reference")
    if reference is None:
        repository = (
            _package_value(package, "image_repository", "repository")
            or "localhost/vonk/recipe-build"
        )
        reference = f"{repository}@sha256:{digest}"
    if type(reference) is not str or not reference.endswith(f"@sha256:{digest}"):
        raise HarnessCompileError(
            "built image receipt reference does not match its digest"
        )
    return reference, digest


def _settings(
    recipe: RecipeDefinition,
    supplied: object,
) -> dict[str, object]:
    settings = recipe.settings
    values: dict[str, object] = {}
    for name in ("context_tokens", "concurrency", "max_batch_tokens"):
        setting = getattr(settings, name, None)
        if setting is not None:
            values[name] = setting.value
    values.update({name: setting.value for name, setting in settings.knobs.items()})
    if supplied is not None:
        if not isinstance(supplied, Mapping) or any(
            type(name) is not str for name in supplied
        ):
            raise HarnessCompileError("canonical settings are invalid")
        unknown = set(supplied) - set(values)
        if unknown:
            raise HarnessCompileError("runtime settings contain undeclared names")
        values.update(supplied)
    return values


def _argv(recipe: RecipeDefinition, settings: Mapping[str, object]) -> tuple[str, ...]:
    entrypoint = tuple(recipe.runtime.entrypoint)
    executable = Path(entrypoint[0]).name
    if entrypoint[0].startswith("/"):
        path = Path(entrypoint[0])
        if (
            not entrypoint[0].startswith("/opt/vonk/bin/")
            or path.name in {"sh", "bash", "dash", "env", "busybox"}
            or "/../" in entrypoint[0]
            or "//" in entrypoint[0]
        ):
            raise HarnessCompileError(
                "recipe entrypoint is outside the trusted harness path"
            )
    elif executable not in canonical_harness(recipe.runtime.engine).executables:
        raise HarnessCompileError("recipe entrypoint does not match its engine harness")
    result = list(entrypoint[1:])
    for argument in recipe.runtime.arguments:
        # Preserve engine option spelling exactly; argv is not shell text.
        flag = f"--{argument.name}"
        value = (
            argument.value if argument.setting is None else settings[argument.setting]
        )
        if type(value) is bool:
            if value:
                result.append(flag)
        else:
            result.extend((flag, _scalar(value, f"recipe argument {argument.name}")))
    _validate_argv_size(result)
    return tuple(result)


def _environment(
    recipe: RecipeDefinition,
) -> tuple[tuple[tuple[str, str], ...], tuple[RuntimeWritablePath, ...]]:
    """Compile the recipe environment plus its declared runtime requirements.

    A recipe may request a platform capability by name; it never authors the
    resolved path or its ownership.  The declaration is consumed here and the
    resolved paths become part of the same central contract the runtime is
    validated against.
    """
    supplied: list[tuple[str, str]] = []
    for item in recipe.runtime.environment:
        if item.name == RUNTIME_REQUIREMENT_DECLARATION:
            supplied.append(
                (item.name, _scalar(item.value, "runtime requirement declaration"))
            )
            continue
        if (
            _SAFE_ENV_NAME.fullmatch(item.name) is None
            or item.name in PLATFORM_OWNED_ENVIRONMENT_NAMES
        ):
            raise HarnessCompileError(
                f"recipe environment is platform-owned or invalid: {item.name}"
            )
        supplied.append(
            (item.name, _scalar(item.value, f"recipe environment {item.name}"))
        )
    try:
        declared, remaining = split_requirements(supplied)
        requirement_paths, requirement_environment = resolve_requirements(
            recipe.runtime.engine, declared
        )
        environment = effective_environment(recipe.runtime.engine, remaining)
    except (TypeError, ValueError) as error:
        raise HarnessCompileError(str(error)) from error
    return (
        _merge_environment(environment, requirement_environment),
        (
            *writable_paths(recipe.runtime.engine),
            *requirement_paths,
        ),
    )


def _merge_environment(
    environment: tuple[tuple[str, str], ...],
    requirement_environment: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    names = {name for name, _value in environment}
    for name, _value in requirement_environment:
        if name in names:
            raise HarnessCompileError(
                f"runtime requirement environment collides with the recipe: {name}"
            )
    return (*environment, *requirement_environment)


def _primary_model_revision(
    recipe: RecipeDefinition, models: Mapping[str, ModelDefinition]
) -> str:
    selection = recipe.models[0]
    primary = next(
        (
            model
            for model in models.values()
            if model.identity.publisher == selection.model.publisher
            and model.identity.slug == selection.model.slug
        ),
        None,
    )
    if primary is None:
        raise HarnessCompileError("recipe primary model is missing")
    if isinstance(primary.source, GitHubReleaseSource):
        # A release asset source pins a release id rather than a commit.
        return selection.model.content_sha256
    return primary.source.revision


def _with_primary_model_revision(
    recipe: RecipeDefinition,
    models: Mapping[str, ModelDefinition],
    environment: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, str], ...]:
    # A published recipe may still author the literal it is migrating away
    # from; keep it exactly as written (value and order) so its launch identity
    # does not move before the recipe itself drops it.
    if any(name == MODEL_REVISION_ENVIRONMENT_NAME for name, _value in environment):
        return environment
    revision = _primary_model_revision(recipe, models)
    return (*environment, (MODEL_REVISION_ENVIRONMENT_NAME, revision))


def _model_mounts(
    recipe: RecipeDefinition, models: Mapping[str, ModelDefinition], role: str
) -> tuple[tuple[SpecArtifact, HarnessMount], ...]:
    try:
        validate_recipe_models(recipe, models)
    except ContractResolutionError as error:
        raise HarnessCompileError(str(error)) from error
    by_identity = {(m.identity.publisher, m.identity.slug): m for m in models.values()}
    selected: list[tuple[SpecArtifact, HarnessMount]] = []
    mounts_by_target: dict[str, HarnessMount] = {}
    placed: set[tuple[str, str]] = set()
    for selection in recipe.models:
        model = by_identity[(selection.model.publisher, selection.model.slug)]
        files = {item.id: item for item in model.files}
        for selector in selection.files:
            if role not in selector.roles:
                continue
            source = f"/run/vonk/models/{selection.id}/{selector.file_id}"
            placement = (selector.mount.target, files[selector.file_id].path)
            if placement in placed:
                raise HarnessCompileError(
                    f"model files collide at mount target: {placement[0]}/{placement[1]}"
                )
            placed.add(placement)
            mount = mounts_by_target.setdefault(
                selector.mount.target,
                HarnessMount(
                    f"/run/vonk/models/{selection.id}",
                    selector.mount.target,
                    read_only=True,
                ),
            )
            selected.append(
                (
                    SpecArtifact(
                        id=selector.id,
                        selection_id=selection.id,
                        file_id=selector.file_id,
                        path=files[selector.file_id].path,
                        roles=list(selector.roles),
                        mount=SpecModelMount(
                            source=source, target=selector.mount.target
                        ),
                        model=SpecModelIdentity(
                            publisher=selection.model.publisher,
                            slug=selection.model.slug,
                            content_sha256=selection.model.content_sha256,
                        ),
                    ),
                    mount,
                )
            )
    if not selected:
        raise HarnessCompileError("mapped role has no selected model files")
    return tuple(selected)


_PLACED_BY_ENVIRONMENT = frozenset(
    {
        "aldrise",
        "atlas",
        "basalt",
        "diffusers",
        "ds4",
        "ds41-fast",
        "dsgb10",
        "flare",
        "gr8",
        "janght-cuda",
        "kimi-fast",
        "qwengb10",
        "rexl3",
        "spark-engine",
        "tessera",
        "vllm-omni",
    }
)


def places_from_environment(engine: str) -> bool:
    """Whether the engine's wrapper reads the platform's VONK_* placement.

    The compiler adds no rank arguments for such an engine. The one owner of the
    answer.
    """

    return engine in _PLACED_BY_ENVIRONMENT


def _has_flag(command: Sequence[str], name: str) -> bool:
    wanted = name.removeprefix("--").replace("_", "-")
    return any(
        item.startswith("--") and item[2:].split("=", 1)[0].replace("_", "-") == wanted
        for item in command
    )


def _metrics_args(slug: str, command: list[str]) -> list[str]:
    """Switch on the engine metrics endpoint where the engine has it off.

    The one platform-owned place for the argv half of "metrics always on":
    SGLang serves ``/metrics`` only with ``--enable-metrics`` (llama.cpp's
    switch is the ``LLAMA_ARG_ENDPOINT_METRICS`` telemetry environment). A
    recipe that already passes the flag is left as authored.

    A recipe without ``--model-path`` launches through the creator's own
    launcher, which builds the SGLang argv itself (and enables metrics there)
    and rejects flags it does not know, so it gets nothing appended.
    """
    if (
        slug == EngineFormat.SGLANG
        and _has_flag(command, "model-path")
        and not _has_flag(command, "enable-metrics")
    ):
        command.append("--enable-metrics")
    return command


def _distributed_args(
    recipe: RecipeDefinition,
    command: list[str],
    *,
    role: str,
    rank: int,
) -> list[str]:
    topology = recipe.topology
    if topology.mode != "distributed":
        return command

    def has(name: str) -> bool:
        return _has_flag(command, name)

    if recipe.runtime.engine == "sglang":
        if not has("nnodes"):
            command.extend(("--nnodes", str(topology.node_count)))
        if not has("node-rank"):
            command.extend(("--node-rank", str(rank)))
        if not has("dist-init-addr"):
            command.extend(("--dist-init-addr", "VONK_MASTER_ADDR:VONK_MASTER_PORT"))
        return command
    if recipe.runtime.engine == "vllm":
        parallelism = topology.parallelism
        if not has("tensor-parallel-size"):
            command.extend(("--tensor-parallel-size", str(parallelism.tensor)))
        if not has("pipeline-parallel-size"):
            command.extend(("--pipeline-parallel-size", str(parallelism.pipeline)))
        if parallelism.backend in {"mp", "ray"} and not has(
            "distributed-executor-backend"
        ):
            command.extend(("--distributed-executor-backend", parallelism.backend))
        if not has("nnodes"):
            command.extend(("--nnodes", str(topology.node_count)))
        if not has("node-rank"):
            command.extend(("--node-rank", str(rank)))
        if role == "worker" and not has("headless"):
            command.append("--headless")
        return command
    if recipe.runtime.engine == "tensorfold":
        # One rank per node. The recipe wrapper resolves the two placeholders
        # from the platform's placement environment, as the SGLang wrappers
        # resolve --dist-init-addr.
        if not has("tp"):
            command.extend(("--tp", str(topology.node_count)))
        if not has("rank"):
            command.extend(("--rank", str(rank)))
        if not has("master"):
            command.extend(("--master", "VONK_MASTER_ADDR"))
        if not has("master-port"):
            command.extend(("--master-port", "VONK_MASTER_PORT"))
        return command
    if places_from_environment(recipe.runtime.engine):
        return command
    raise HarnessCompileError(
        f"distributed topology is not supported by the {recipe.runtime.engine} harness"
    )


def validate_runtime_policy(recipe: RecipeDefinition) -> None:
    """Apply the platform's argument and environment policy to a runtime.

    This is the check ``compile_canonical_harness`` makes on the arguments and
    environment, followed by the agent launch plan's own argv and environment
    rules on the compiled result (platform entries included). The recipe
    library runs it on every recipe at its option combinations, so a recipe
    the compiled plan would refuse fails in recipes CI, not at install time.
    """

    environment, _paths = _environment(recipe)
    argv = _argv(recipe, _settings(recipe, None))
    try:
        _WIRE_ENVIRONMENT.validate_python(
            [{"name": name, "value": value} for name, value in environment]
        )
        _WIRE_ARGV.validate_python(list(argv))
    except ValidationError as error:
        raise HarnessCompileError(
            f"compiled runtime is refused by the launch plan contract: {error}"
        ) from error


def compile_canonical_harness(
    recipe: RecipeDefinition,
    models: Mapping[str, ModelDefinition],
    package: object,
    *,
    role: str,
    rank: int,
    settings: Mapping[str, object] | None = None,
) -> tuple[HarnessProjection, tuple[SpecArtifact, ...], str]:
    slug = recipe.runtime.engine
    if slug not in _BUILTINS:
        raise HarnessCompileError(f"unknown execution harness: {slug}")
    topology = recipe.topology
    if (
        role not in {item.name for item in topology.roles}
        or rank < 0
        or rank >= topology.node_count
    ):
        raise HarnessCompileError("mapped topology role or rank is invalid")
    role_decl = next(item for item in topology.roles if item.name == role)
    offset = 0
    for item in topology.roles:
        if item.name == role:
            break
        offset += item.count
    if rank >= offset + role_decl.count or rank < offset:
        raise HarnessCompileError("mapped topology role and rank are inconsistent")
    image, image_digest = _image(package)
    environment, runtime_paths = _environment(recipe)
    mounts = _model_mounts(recipe, models, role)
    environment = _with_primary_model_revision(recipe, models, environment)
    command = list(_argv(recipe, _settings(recipe, settings)))
    entry = tuple(recipe.runtime.entrypoint)
    # The recipe entrypoint is the sole launch authority.  Short names remain
    # valid contract values and are executed exactly as authored.
    command.insert(0, entry[0])
    # Built-in launchers receive the canonical mounted target directly when a
    # recipe names /models. SGLang wrappers are a special case: their
    # packaged entrypoint owns the /models -> target rewrite (some profiles
    # need that wrapper boundary for a drafter or target-only layout).
    primary_target = mounts[0][1].target
    if slug != "sglang":
        command = [primary_target if value == "/models" else value for value in command]
    command = _distributed_args(recipe, command, role=role, rank=rank)
    command = _metrics_args(slug, command)
    interface = recipe.interfaces[0]
    if interface.adapter == "openai":
        if "--host" not in command:
            command.extend(("--host", "0.0.0.0"))
        port = serving_port(interface.port, node_count=topology.node_count)
        if "--port" not in command:
            command.extend(("--port", str(port)))
        else:
            command = rebind_port_argument(command, interface.port, port)
    elif "--output-dir" not in command:
        command.extend(("--output-dir", "/outputs"))
    _validate_argv_size(command)
    model_mounts: list[HarnessMount] = []
    for _artifact, mount in mounts:
        if mount not in model_mounts:
            model_mounts.append(mount)
    validate_paths(slug, runtime_paths, dict(environment))
    projection = HarnessProjection(
        slug=slug,
        contract_version=1,
        command=tuple(command),
        image=image,
        network_mode="none",
        user="10001:10001",
        gpu="nvidia-gpu" in canonical_harness(slug).capability_requirements,
        model_mounts=tuple(model_mounts),
        output_mount=HarnessMount(
            "/run/vonk/outputs", "/outputs", read_only=False, isolated=True
        ),
        input_mount=(
            HarnessMount("/run/vonk/inputs", "/inputs", read_only=True, isolated=True)
            if interface.adapter != "openai"
            else None
        ),
        environment=environment,
        writable_paths=runtime_paths,
        telemetry=telemetry_contract(slug),
        binding=HarnessBinding(
            harness_content_sha256=canonical_harness(slug).content_sha256,
            execution_content_sha256=_digest(recipe.execution.model_dump(mode="json")),
            topology_node_count=topology.node_count,
            role=role,
            rank=rank,
        ),
    )
    validate_projection(projection)
    return projection, tuple(artifact for artifact, _mount in mounts), image_digest


__all__ = ["compile_canonical_harness"]

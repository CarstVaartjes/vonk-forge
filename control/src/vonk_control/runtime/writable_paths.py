"""Central writable-path contract for built-in runtime engines.

Runtime images are deliberately allowed to contain precompiled code and
read-only model data.  Only paths in this module may receive runtime writes.
The contract is emitted by the harness compiler so an image's baked-in ENV or
a recipe-local override cannot silently move writes into the image root.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from vonk_agent_protocol.telemetry import EngineFormat
from vonk_control.fleet_projection.host_checks import MIB
from vonk_control.harnesses.errors import HarnessCompileError


@dataclass(frozen=True, slots=True)
class RuntimeWritablePath:
    """One runtime directory, mounted below the writable output mount."""

    name: str
    path: str
    persistent: bool
    source: str = "outputs"


@dataclass(frozen=True, slots=True)
class EngineTelemetryContract:
    """Telemetry endpoint and privacy settings owned by an engine harness."""

    adapter: str
    path: str | None
    environment: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class RuntimeRequirement:
    """A named runtime capability a recipe may request by name.

    A recipe that needs engine scratch space requests the requirement; it never
    authors the host path, the environment value, or the ownership.  The
    platform resolves the name to concrete writable paths below the output
    mount plus the environment names that point at them, so a recipe cannot
    move a cache root and a new engine's scratch space is one reviewed entry
    here rather than another per-recipe list.
    """

    name: str
    paths: tuple[RuntimeWritablePath, ...]
    environment: tuple[tuple[str, str], ...]
    engines: frozenset[str]


# The one environment name a recipe may use to declare runtime requirements.
# The platform consumes and removes it before the runtime environment is
# serialized; it is never forwarded to the engine.
RUNTIME_REQUIREMENT_DECLARATION = "VONK_RUNTIME_REQUIREMENTS"

# The primary Model's revision is injected by the compiler under this name
# when the recipe does not carry it. A published recipe's explicit value stays
# as authored until its recipe drops the literal.
MODEL_REVISION_ENVIRONMENT_NAME = "VONK_MODEL_REVISION"

_RUNTIME_REQUIREMENTS: dict[str, RuntimeRequirement] = {
    "tilelang-cache": RuntimeRequirement(
        name="tilelang-cache",
        paths=(
            RuntimeWritablePath("tilelang", "/outputs/cache/tilelang", True),
            RuntimeWritablePath("tilelang-tmp", "/outputs/tmp/tilelang", False),
        ),
        environment=(
            ("TILELANG_CACHE_DIR", "/outputs/cache/tilelang"),
            ("TILELANG_TMP_DIR", "/outputs/tmp/tilelang"),
        ),
        engines=frozenset({"vllm", "sglang", "tensorrt-llm"}),
    ),
}
_REQUIREMENT_NAME = re.compile(r"^[a-z][a-z0-9-]{0,63}$")


_COMMON_PATHS = (
    RuntimeWritablePath("home", "/outputs/cache/home", True),
    RuntimeWritablePath("xdg-cache", "/outputs/cache", True),
    RuntimeWritablePath("xdg-config", "/outputs/cache/config", True),
    RuntimeWritablePath("temporary", "/outputs/tmp", False),
)

_PYTHON_PATHS = (
    RuntimeWritablePath("huggingface", "/outputs/cache/huggingface", True),
    RuntimeWritablePath(
        "transformers", "/outputs/cache/huggingface/transformers", True
    ),
    RuntimeWritablePath("torch", "/outputs/cache/torch", True),
    RuntimeWritablePath("torch-extensions", "/outputs/cache/torch_extensions", True),
    RuntimeWritablePath("torchinductor", "/outputs/cache/torchinductor", True),
    RuntimeWritablePath("triton", "/outputs/cache/triton", True),
    RuntimeWritablePath("cuda", "/outputs/cache/cuda", True),
    RuntimeWritablePath("uv", "/outputs/cache/uv", True),
)

_VLLM_PATHS = (RuntimeWritablePath("vllm", "/outputs/cache/vllm", True),)

_ENGINE_PATHS: dict[str, tuple[RuntimeWritablePath, ...]] = {
    "vllm": (*_COMMON_PATHS, *_PYTHON_PATHS, *_VLLM_PATHS),
    "sglang": (*_COMMON_PATHS, *_PYTHON_PATHS),
    "tensorrt-llm": (*_COMMON_PATHS, *_PYTHON_PATHS),
    "llama-cpp": _COMMON_PATHS,
    "ds4": (*_COMMON_PATHS, *_PYTHON_PATHS),
    "tensorfold": (*_COMMON_PATHS, *_PYTHON_PATHS),
    "exllamav3": (*_COMMON_PATHS, *_PYTHON_PATHS),
    "pytorch-server": (*_COMMON_PATHS, *_PYTHON_PATHS),
    "gr8": _COMMON_PATHS,
    "tessera": _COMMON_PATHS,
    "qwengb10": _COMMON_PATHS,
    "flare": _COMMON_PATHS,
    "dsgb10": _COMMON_PATHS,
    "basalt": _COMMON_PATHS,
    "kimi-fast": _COMMON_PATHS,
    "ds41-fast": _COMMON_PATHS,
    "aldrise": _COMMON_PATHS,
    "spark-engine": _COMMON_PATHS,
    "atlas": _COMMON_PATHS,
    "nosia": _COMMON_PATHS,
    "nemochonk-engine": _COMMON_PATHS,
    "rexl3": _COMMON_PATHS,
    "hibana": (*_COMMON_PATHS, *_PYTHON_PATHS),
    "janght-cuda": _COMMON_PATHS,
    "diffusers": (*_COMMON_PATHS, *_PYTHON_PATHS),
    "vllm-omni": (*_COMMON_PATHS, *_PYTHON_PATHS, *_VLLM_PATHS),
    "comfyui": (*_COMMON_PATHS, *_PYTHON_PATHS),
    "pytorch-pipeline": (*_COMMON_PATHS, *_PYTHON_PATHS),
}

# These endpoints mirror the agent's managed-runtime telemetry producer. An
# endpoint is advertised only where that producer has an allowlisted parser.
# The privacy flags are source-backed by the reviewed recipe Dockerfiles and
# wrappers: vLLM's image defaults, SGLang's ``small-dual`` image, ComfyUI's
# recipe contract, and the Hugging Face based media/runtime images.
_ENGINE_TELEMETRY: dict[str, EngineTelemetryContract] = {
    "vllm": EngineTelemetryContract(
        "vllm",
        "/metrics",
        (("HF_HUB_DISABLE_TELEMETRY", "1"), ("VLLM_NO_USAGE_STATS", "1")),
    ),
    "sglang": EngineTelemetryContract(
        "sglang",
        "/metrics",
        (("HF_HUB_DISABLE_TELEMETRY", "1"), ("SGLANG_DISABLE_USAGE_REPORT", "1")),
    ),
    "tensorrt-llm": EngineTelemetryContract("unsupported", None),
    # llama.cpp serves /metrics only when asked; the platform always asks and a
    # recipe cannot override it. SGLang's switch is an argument (_metrics_args).
    EngineFormat.LLAMA_CPP: EngineTelemetryContract(
        EngineFormat.LLAMA_CPP, "/metrics", (("LLAMA_ARG_ENDPOINT_METRICS", "1"),)
    ),
    # ds4 serves no /metrics at its pinned revisions; the monitor reads nothing.
    "ds4": EngineTelemetryContract(
        "ds4", "/metrics", (("HF_HUB_DISABLE_TELEMETRY", "1"),)
    ),
    # TensorFold does serve /metrics (tensorfold: names, read by the agent's
    # monitor). These adapter and path values have no reader and are part of the
    # launch identity, so they stay as they are.
    "tensorfold": EngineTelemetryContract(
        "unsupported", None, (("HF_HUB_DISABLE_TELEMETRY", "1"),)
    ),
    # ExLlamaV3 serves no /metrics; unsupported like TensorFold.
    "exllamav3": EngineTelemetryContract(
        "unsupported", None, (("HF_HUB_DISABLE_TELEMETRY", "1"),)
    ),
    "diffusers": EngineTelemetryContract(
        "unsupported", None, (("HF_HUB_DISABLE_TELEMETRY", "1"),)
    ),
    "comfyui": EngineTelemetryContract(
        "comfyui",
        "/queue",
        (("COMFYUI_DISABLE_TELEMETRY", "1"), ("HF_HUB_DISABLE_TELEMETRY", "1")),
    ),
    "pytorch-pipeline": EngineTelemetryContract(
        "unsupported", None, (("HF_HUB_DISABLE_TELEMETRY", "1"),)
    ),
}

# The generic PyTorch server serves no engine-defined /metrics: the same contract
# as ExLlamaV3, bound once rather than restated.
_ENGINE_TELEMETRY["pytorch-server"] = _ENGINE_TELEMETRY["exllamav3"]
# gr8's front end serves vLLM-named /metrics and the agent parses it as the vllm
# format; this adapter and path pair has no reader and stays as launch identity.
_ENGINE_TELEMETRY["gr8"] = _ENGINE_TELEMETRY["exllamav3"]
# tessera serves /metrics with tessera:* names and the agent parses it as the
# tessera format; this adapter and path pair has no reader and stays as launch identity.
_ENGINE_TELEMETRY["tessera"] = _ENGINE_TELEMETRY["exllamav3"]
# qwengb10's front end has no agent parser either: launch identity only.
_ENGINE_TELEMETRY["qwengb10"] = _ENGINE_TELEMETRY["exllamav3"]
# flare serves flare_* metrics the agent has no parser for yet: launch identity only.
_ENGINE_TELEMETRY["flare"] = _ENGINE_TELEMETRY["exllamav3"]
# dsgb10 likewise: launch identity only.
_ENGINE_TELEMETRY["dsgb10"] = _ENGINE_TELEMETRY["exllamav3"]
# basalt likewise: launch identity only.
_ENGINE_TELEMETRY["basalt"] = _ENGINE_TELEMETRY["exllamav3"]
# kimi-fast's kimi-serve has no agent parser either: launch identity only.
_ENGINE_TELEMETRY["kimi-fast"] = _ENGINE_TELEMETRY["exllamav3"]
# ds41-fast's ds41-serve serves /metrics with ds41_* names and the agent parses
# it as the ds41-fast format; this adapter and path pair stays as launch identity.
_ENGINE_TELEMETRY["ds41-fast"] = _ENGINE_TELEMETRY["exllamav3"]
# aldrise's q4_http serves /metrics, but the agent has no parser for it: launch identity only.
_ENGINE_TELEMETRY["aldrise"] = _ENGINE_TELEMETRY["exllamav3"]
# spark-engine serves vLLM-named /metrics (vllm:*) and the agent parses it as
# the vllm format, like gr8; this adapter and path pair stays as launch identity.
_ENGINE_TELEMETRY["spark-engine"] = _ENGINE_TELEMETRY["exllamav3"]
# atlas (Enntity SparkGLM) has no agent parser either: launch identity only.
_ENGINE_TELEMETRY["atlas"] = _ENGINE_TELEMETRY["exllamav3"]
# nosia (dilolabs nosia-nano) has no agent parser either: launch identity only.
_ENGINE_TELEMETRY["nosia"] = _ENGINE_TELEMETRY["exllamav3"]
# nemochonk-engine (MiaAI-Lab) has no agent parser either: launch identity only.
_ENGINE_TELEMETRY["nemochonk-engine"] = _ENGINE_TELEMETRY["exllamav3"]
# rexl3 serves /metrics with rexl3_* names and the agent parses it as the rexl3
# format; this adapter and path pair stays as launch identity.
_ENGINE_TELEMETRY["rexl3"] = _ENGINE_TELEMETRY["exllamav3"]
# hibana (Python/PyTorch server) has no agent parser either: launch identity only.
_ENGINE_TELEMETRY["hibana"] = _ENGINE_TELEMETRY["exllamav3"]
# janght-cuda (jjang-ai ds41-serve with the ds41j worker) has no agent parser either: launch identity only.
_ENGINE_TELEMETRY["janght-cuda"] = _ENGINE_TELEMETRY["exllamav3"]
# vLLM-Omni's API is loopback-only inside a job, so the monitor reads nothing
# (unsupported, as ExLlamaV3); the usage-stats opt-out is platform-owned because
# job ranks run on the host network. The opt-out names are vLLM's.
_ENGINE_TELEMETRY["vllm-omni"] = EngineTelemetryContract(
    _ENGINE_TELEMETRY["exllamav3"].adapter, None, _ENGINE_TELEMETRY["vllm"].environment
)

# DO_NOT_TRACK is the engine-independent opt-out convention; the platform sets
# it for every runtime so recipes never carry it.
_ENGINE_TELEMETRY = {
    _slug: EngineTelemetryContract(
        _contract.adapter,
        _contract.path,
        (*_contract.environment, ("DO_NOT_TRACK", "1")),
    )
    for _slug, _contract in _ENGINE_TELEMETRY.items()
}

# These names are paths rather than recipe tuning knobs. They are injected by
# the platform; a recipe cannot repeat them, move them, or introduce a second
# writable root.
_ENGINE_ENVIRONMENT: dict[str, dict[str, str]] = {
    "vllm": {
        "HOME": "/outputs/cache/home",
        "XDG_CACHE_HOME": "/outputs/cache",
        "XDG_CONFIG_HOME": "/outputs/cache/config",
        "TMPDIR": "/outputs/tmp",
        "HF_HOME": "/outputs/cache/huggingface",
        "TRANSFORMERS_CACHE": "/outputs/cache/huggingface/transformers",
        "VLLM_CACHE_ROOT": "/outputs/cache/vllm",
        "TRITON_CACHE_DIR": "/outputs/cache/triton",
        "TORCH_HOME": "/outputs/cache/torch",
        "TORCH_EXTENSIONS_DIR": "/outputs/cache/torch_extensions",
        "TORCHINDUCTOR_CACHE_DIR": "/outputs/cache/torchinductor",
        "CUDA_CACHE_PATH": "/outputs/cache/cuda",
        "UV_CACHE_DIR": "/outputs/cache/uv",
    },
    "sglang": {
        "HOME": "/outputs/cache/home",
        "XDG_CACHE_HOME": "/outputs/cache",
        "XDG_CONFIG_HOME": "/outputs/cache/config",
        "TMPDIR": "/outputs/tmp",
        "HF_HOME": "/outputs/cache/huggingface",
        "TRANSFORMERS_CACHE": "/outputs/cache/huggingface/transformers",
        "TORCH_HOME": "/outputs/cache/torch",
        "TORCH_EXTENSIONS_DIR": "/outputs/cache/torch_extensions",
        "TORCHINDUCTOR_CACHE_DIR": "/outputs/cache/torchinductor",
        "TRITON_CACHE_DIR": "/outputs/cache/triton",
    },
}
for _slug in (
    "tensorrt-llm",
    "ds4",
    "tensorfold",
    "exllamav3",
    "pytorch-server",
    "hibana",
    "diffusers",
    "comfyui",
    "pytorch-pipeline",
):
    _ENGINE_ENVIRONMENT[_slug] = dict(_ENGINE_ENVIRONMENT["sglang"])
_ENGINE_ENVIRONMENT["vllm-omni"] = dict(_ENGINE_ENVIRONMENT["vllm"])
_HOME_NAMES = ("HOME", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "TMPDIR")
for _name in _HOME_NAMES:
    _ENGINE_ENVIRONMENT["llama-cpp"] = {
        **_ENGINE_ENVIRONMENT.get("llama-cpp", {}),
        _name: dict(_ENGINE_ENVIRONMENT["sglang"])[_name],
    }
for _slug in (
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
    "janght-cuda",
):
    _ENGINE_ENVIRONMENT[_slug] = {
        _name: _ENGINE_ENVIRONMENT["ds4"][_name] for _name in _HOME_NAMES
    }

_OPTIONAL_PATH_NAMES = frozenset(
    {
        "FLASHINFER_WORKSPACE_BASE",
        "VLLM_FLASHINFER_AUTOTUNE_CACHE_DIR",
        "TILELANG_CACHE_DIR",
        "TILELANG_TMP_DIR",
        "B12X_CUTE_COMPILE_CACHE_DIR",
        "TVM_CACHE_DIR",
        "TVM_FFI_CACHE_DIR",
        "TORCH_FR_DUMP_TEMP_FILE",
        "TORCH_NCCL_DEBUG_INFO_PIPE_FILE",
    }
)
_PATH_NAMES = (
    frozenset(
        name for environment in _ENGINE_ENVIRONMENT.values() for name in environment
    )
    | _OPTIONAL_PATH_NAMES
)
_RESERVED_PATH_NAMES = _PATH_NAMES | _OPTIONAL_PATH_NAMES
MEDIA_URL_MAX_BYTES = 268_435_456
# The one place the web-link media download maximum is spelled.
# Every engine learns the platform maximum for web-link media downloads; the
# vLLM harness also gets vLLM's and SMG's own limit variables. Never a flag:
# unknown flags kill some engines at startup.
_MEDIA_URL_ENVIRONMENT = (("VONK_MEDIA_URL_MAX_BYTES", str(MEDIA_URL_MAX_BYTES)),)
_VLLM_MEDIA_URL_ENVIRONMENT = (
    ("VLLM_MAX_MEDIA_DOWNLOAD_SIZE_MB", str(MEDIA_URL_MAX_BYTES // MIB)),
    ("VLLM_MAX_MEDIA_REQUEST_DOWNLOAD_SIZE_MB", str(MEDIA_URL_MAX_BYTES // MIB)),
    ("SMG_IMAGE_MAX_INPUT_BYTES", str(MEDIA_URL_MAX_BYTES)),
    ("SMG_VIDEO_MAX_INPUT_BYTES", str(MEDIA_URL_MAX_BYTES)),
    ("SMG_AUDIO_MAX_INPUT_BYTES", str(MEDIA_URL_MAX_BYTES)),
)
_VLLM_MEDIA_SLUGS = frozenset({"vllm"})
_MEDIA_ENV_NAMES = frozenset(
    name for name, _value in (*_MEDIA_URL_ENVIRONMENT, *_VLLM_MEDIA_URL_ENVIRONMENT)
)
_TELEMETRY_ENV_NAMES = frozenset(
    name
    for contract in _ENGINE_TELEMETRY.values()
    for name, _value in contract.environment
)


# Process and fabric variables the platform sets on every workload, beyond the
# per-engine path and telemetry variables above (those are not repeated here).
_PROCESS_AND_FABRIC_NAMES = frozenset(
    {
        "PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "LD_PRELOAD",
        "NCCL_SOCKET_IFNAME",
        "NCCL_IB_HCA",
        "NCCL_IB_GID_INDEX",
        "TP_SOCKET_IFNAME",
        "GLOO_SOCKET_IFNAME",
    }
)


PLATFORM_OWNED_ENVIRONMENT_NAMES = (
    _PROCESS_AND_FABRIC_NAMES
    | _RESERVED_PATH_NAMES
    | _TELEMETRY_ENV_NAMES
    | _MEDIA_ENV_NAMES
)
"""Every environment variable name a recipe may not set (the one owner).

The recipe edge refuses these and ``platform-features`` publishes them to
recipes CI."""


def writable_paths(
    slug: str, requirements: Iterable[str] = ()
) -> tuple[RuntimeWritablePath, ...]:
    """Return the writable directories owned by the platform harness.

    The engine contract comes first and is never optional.  Declared
    requirements append their resolved paths, so every consumer sees the exact
    same ordered set the compiler validated.
    """
    base = _ENGINE_PATHS.get(slug)
    if base is None:
        raise _compile_error(f"runtime writable-path contract is unavailable: {slug}")
    resolved, _environment = _requirement_resolution(slug, tuple(requirements))
    return (*base, *resolved)


def resolve_requirements(
    slug: str, declared: Iterable[str]
) -> tuple[tuple[RuntimeWritablePath, ...], tuple[tuple[str, str], ...]]:
    """Resolve declared requirement names to platform paths and environment."""
    return _requirement_resolution(slug, tuple(declared))


def split_requirements(
    supplied: Iterable[tuple[str, str]],
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Separate a recipe's requirement declaration from its environment.

    The declaration is returned in authored order and removed from the
    environment the runtime receives.  A repeated or malformed declaration is
    rejected rather than merged.
    """
    declared: list[str] = []
    remaining: list[tuple[str, str]] = []
    seen = False
    for name, value in supplied:
        if name != RUNTIME_REQUIREMENT_DECLARATION:
            remaining.append((name, value))
            continue
        if seen:
            raise _compile_error("runtime requirement declaration is repeated")
        seen = True
        for item in value.split(","):
            requirement = item.strip()
            if _REQUIREMENT_NAME.fullmatch(requirement) is None:
                raise _compile_error(
                    f"runtime requirement name is invalid: {requirement}"
                )
            declared.append(requirement)
    if len(set(declared)) != len(declared):
        raise _compile_error("runtime requirement declaration is repeated")
    return tuple(declared), tuple(remaining)


def _requirement_resolution(
    slug: str, declared: tuple[str, ...]
) -> tuple[tuple[RuntimeWritablePath, ...], tuple[tuple[str, str], ...]]:
    if not declared:
        return (), ()
    if slug not in _ENGINE_PATHS:
        raise _compile_error(f"runtime writable-path contract is unavailable: {slug}")
    paths: list[RuntimeWritablePath] = []
    environment: list[tuple[str, str]] = []
    for name in declared:
        requirement = _RUNTIME_REQUIREMENTS.get(name)
        if requirement is None:
            raise _compile_error(f"runtime requirement is unavailable: {name}")
        if slug not in requirement.engines:
            raise _compile_error(
                f"runtime requirement is not supported by this engine: {name}"
            )
        paths.extend(requirement.paths)
        environment.extend(requirement.environment)
    return tuple(paths), tuple(environment)


def telemetry_contract(slug: str) -> EngineTelemetryContract:
    try:
        return _ENGINE_TELEMETRY[slug]
    except KeyError as exc:
        raise _compile_error(
            f"runtime telemetry contract is unavailable: {slug}"
        ) from exc


def reject_recipe_environment(slug: str, supplied: Iterable[tuple[str, str]]) -> None:
    """Reject reserved path variables before the platform adds its defaults."""
    if slug not in _ENGINE_ENVIRONMENT:
        raise _compile_error(f"runtime writable-path contract is unavailable: {slug}")
    for name, _value in supplied:
        if name in _TELEMETRY_ENV_NAMES:
            raise _compile_error(
                f"runtime telemetry variable is platform-owned: {name}"
            )
        if name in _RESERVED_PATH_NAMES:
            raise _compile_error(
                f"runtime writable path variable is platform-owned: {name}"
            )


def environment(
    slug: str, supplied: Iterable[tuple[str, str]]
) -> tuple[tuple[str, str], ...]:
    """Return defaults and reject recipe ownership of reserved path names."""
    supplied = tuple(supplied)
    reject_recipe_environment(slug, supplied)
    return _merge_environment(slug, supplied, allow_reserved=False)


def effective_environment(
    slug: str,
    supplied: Iterable[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    supplied = tuple(supplied)
    reject_recipe_environment(slug, supplied)
    return _merge_environment(slug, supplied, allow_reserved=True)


def compile_environment(
    slug: str,
    supplied: Iterable[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    """Compile recipe declarations while rejecting platform-owned telemetry."""
    supplied = tuple(supplied)
    reject_recipe_environment(slug, supplied)
    return _merge_environment(slug, supplied, allow_reserved=True)


def materialize_environment(
    slug: str,
    supplied: Iterable[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    """Materialize an already-centralized projection for runtime serialization."""
    return _merge_environment(slug, supplied, allow_reserved=True)


def _merge_environment(
    slug: str,
    supplied: Iterable[tuple[str, str]],
    *,
    allow_reserved: bool,
) -> tuple[tuple[str, str], ...]:
    defaults = {
        **_environment_defaults(slug),
        **dict(telemetry_contract(slug).environment),
        **dict(_MEDIA_URL_ENVIRONMENT),
        **(dict(_VLLM_MEDIA_URL_ENVIRONMENT) if slug in _VLLM_MEDIA_SLUGS else {}),
    }
    supplied_map: dict[str, str] = {}
    for name, value in supplied:
        if name in supplied_map:
            raise _compile_error(f"runtime environment is repeated: {name}")
        supplied_map[name] = value
    if not allow_reserved:
        for name in supplied_map:
            if name in _RESERVED_PATH_NAMES:
                raise _compile_error(
                    f"runtime writable path variable is platform-owned: {name}"
                )
    for name, expected in defaults.items():
        actual = supplied_map.get(name)
        if (
            actual is not None
            and not allow_reserved
            and name not in _TELEMETRY_ENV_NAMES
        ):
            raise _compile_error(
                f"runtime writable path variable is platform-owned: {name}"
            )
        if actual is not None and actual != expected:
            raise _compile_error(
                f"runtime writable path override is conflicting: {name}"
            )
    merged = {**supplied_map, **defaults}
    return tuple((name, merged[name]) for name in merged)


def validate_paths(
    slug: str,
    paths: Iterable[RuntimeWritablePath],
    env: Mapping[str, str],
) -> None:
    expected = writable_paths(slug)
    actual = tuple(paths)
    # The engine contract is mandatory and ordered; only reviewed requirement
    # paths may follow it.  A recipe cannot reorder, drop, or add to the base.
    if actual[: len(expected)] != expected:
        raise _compile_error(
            "runtime writable paths are not the central engine contract"
        )
    _validate_requirement_paths(actual[len(expected) :], env)
    if len({item.name for item in actual}) != len(actual) or len(
        {item.path for item in actual}
    ) != len(actual):
        raise _compile_error("runtime writable paths are repeated")
    known = {item.path for item in actual}
    for item in actual:
        if (
            type(item.name) is not str
            or not item.name
            or type(item.persistent) is not bool
            or item.source != "outputs"
            or not item.path.startswith("/outputs/")
            or "//" in item.path
            or ".." in PurePosixPath(item.path).parts
            or item.path.endswith("/")
        ):
            raise _compile_error("runtime writable path escapes its output mount")
    for name, value in env.items():
        if name not in _PATH_NAMES:
            continue
        if not value.startswith("/"):
            raise _compile_error(f"runtime path environment is not absolute: {name}")
        if not any(value == path or value.startswith(path + "/") for path in known):
            raise _compile_error(
                f"runtime path environment escapes writable mounts: {name}"
            )


def _validate_requirement_paths(
    extras: tuple[RuntimeWritablePath, ...], env: Mapping[str, str]
) -> None:
    """Accept only the exact resolved paths of declared requirements."""
    remaining = set(extras)
    for requirement in _RUNTIME_REQUIREMENTS.values():
        present = [path for path in requirement.paths if path in remaining]
        if not present:
            continue
        if len(present) != len(requirement.paths):
            raise _compile_error("runtime requirement paths are incomplete")
        for name, value in requirement.environment:
            if env.get(name) != value:
                raise _compile_error(
                    f"runtime requirement environment is incomplete: {name}"
                )
        remaining.difference_update(requirement.paths)
    if remaining:
        raise _compile_error(
            "runtime writable paths are not the central engine contract"
        )


def document(
    slug: str,
    env: Iterable[tuple[str, str]],
    paths: Iterable[RuntimeWritablePath] | None = None,
) -> list[dict[str, object]]:
    values = dict(env)
    resolved = writable_paths(slug) if paths is None else tuple(paths)
    validate_paths(slug, resolved, values)
    return [
        {"name": item.name, "path": item.path, "persistent": item.persistent}
        for item in resolved
    ]


def _compile_error(message: str) -> ValueError:
    return HarnessCompileError(message)


def _environment_defaults(slug: str) -> dict[str, str]:
    defaults = _ENGINE_ENVIRONMENT.get(slug)
    if defaults is None:
        raise _compile_error(f"runtime writable-path contract is unavailable: {slug}")
    return defaults

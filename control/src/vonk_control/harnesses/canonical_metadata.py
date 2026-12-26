"""Strict platform metadata for built-in canonical harnesses.

The recipe catalog owns ModelDefinition and RecipeDefinition documents. The
platform owns this immutable capability table because launcher, capability,
and interface policy are compiler behavior rather than catalog entities.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from types import MappingProxyType

from pydantic import ConfigDict, Field

from vonk_agent_protocol.wire_model import WireModel


class CanonicalHarnessMetadata(WireModel):
    """Immutable platform contract for one built-in Recipe engine."""

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    adapters: tuple[str, ...] = Field(min_length=1)
    capability_requirements: tuple[str, ...] = Field(min_length=1)
    topology_modes: tuple[str, ...] = Field(min_length=1)
    security_exceptions: tuple[str, ...] = ()
    executables: tuple[str, ...] = Field(min_length=1)
    wrapper: str = Field(pattern=r"^/[A-Za-z0-9._/-]+$")

    @property
    def content_sha256(self) -> str:
        encoded = json.dumps(
            self.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


CANONICAL_HARNESSES: tuple[CanonicalHarnessMetadata, ...] = (
    CanonicalHarnessMetadata(
        slug="vllm",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=("model.trust-remote-code",),
        executables=("vllm", "vllm-serve"),
        wrapper="/opt/vonk/bin/vllm",
    ),
    CanonicalHarnessMetadata(
        slug="sglang",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=("model.trust-remote-code",),
        executables=("sglang", "sglang-serve"),
        wrapper="/opt/vonk/bin/sglang-serve",
    ),
    CanonicalHarnessMetadata(
        slug="tensorrt-llm",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single",),
        security_exceptions=(),
        executables=("trtllm-serve", "tensorrt-llm"),
        wrapper="/usr/local/bin/trtllm-serve",
    ),
    CanonicalHarnessMetadata(
        slug="llama-cpp",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single",),
        security_exceptions=(),
        executables=("llama-server", "llama-cpp"),
        wrapper="/opt/vonk/bin/llama-server",
    ),
    CanonicalHarnessMetadata(
        slug="ds4",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("ds4-serve", "ds4"),
        wrapper="/opt/vonk/bin/ds4-serve",
    ),
    CanonicalHarnessMetadata(
        slug="tensorfold",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("tensorfold-serve", "tensorfold"),
        wrapper="/opt/vonk/bin/tensorfold-serve",
    ),
    CanonicalHarnessMetadata(
        slug="exllamav3",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single",),
        security_exceptions=(),
        executables=("exllamav3-serve", "exllamav3"),
        wrapper="/opt/vonk/bin/exllamav3-serve",
    ),
    CanonicalHarnessMetadata(
        slug="pytorch-server",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single",),
        security_exceptions=(),
        executables=("pytorch-server",),
        wrapper="/opt/vonk/bin/pytorch-server",
    ),
    CanonicalHarnessMetadata(
        slug="hibana",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single",),
        security_exceptions=(),
        executables=("hibana-serve",),
        wrapper="/opt/vonk/bin/hibana-serve",
    ),
    CanonicalHarnessMetadata(
        slug="janght-cuda",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("distributed",),
        security_exceptions=(),
        executables=("janght-serve",),
        wrapper="/opt/vonk/bin/janght-serve",
    ),
    CanonicalHarnessMetadata(
        slug="gr8",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("gr8-serve", "gr8"),
        wrapper="/opt/vonk/bin/gr8-serve",
    ),
    CanonicalHarnessMetadata(
        slug="tessera",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("tessera-serve", "tesserax"),
        wrapper="/opt/vonk/bin/tessera-serve",
    ),
    CanonicalHarnessMetadata(
        slug="qwengb10",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("qwengb10-serve", "qwengb10"),
        wrapper="/opt/vonk/bin/qwengb10-serve",
    ),
    CanonicalHarnessMetadata(
        slug="flare",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("flare-serve", "flare"),
        wrapper="/opt/vonk/bin/flare-serve",
    ),
    CanonicalHarnessMetadata(
        slug="dsgb10",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("distributed",),
        security_exceptions=(),
        executables=("dsgb10-serve", "dsgb10_rank"),
        wrapper="/opt/vonk/bin/dsgb10-serve",
    ),
    CanonicalHarnessMetadata(
        slug="basalt",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("basalt-serve", "basalt.spark_dp1_opt"),
        wrapper="/opt/vonk/bin/basalt-serve",
    ),
    CanonicalHarnessMetadata(
        slug="kimi-fast",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("distributed",),
        security_exceptions=(),
        executables=("kimi-fast-serve", "kimi-serve"),
        wrapper="/opt/vonk/bin/kimi-fast-serve",
    ),
    CanonicalHarnessMetadata(
        slug="ds41-fast",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("ds41-fast-serve", "ds41-serve"),
        wrapper="/opt/vonk/bin/ds41-fast-serve",
    ),
    CanonicalHarnessMetadata(
        slug="aldrise",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("aldrise-serve",),
        wrapper="/opt/vonk/bin/aldrise-serve",
    ),
    CanonicalHarnessMetadata(
        slug="spark-engine",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("spark-engine-serve", "spark-engine"),
        wrapper="/opt/vonk/bin/spark-engine-serve",
    ),
    CanonicalHarnessMetadata(
        slug="atlas",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("atlas-serve", "spark"),
        wrapper="/opt/vonk/bin/atlas-serve",
    ),
    CanonicalHarnessMetadata(
        slug="nosia",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single",),
        security_exceptions=(),
        executables=("nosia-serve", "nosia-nano"),
        wrapper="/opt/vonk/bin/nosia-serve",
    ),
    CanonicalHarnessMetadata(
        slug="nemochonk-engine",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single",),
        security_exceptions=(),
        executables=("nemochonk-serve",),
        wrapper="/opt/vonk/bin/nemochonk-serve",
    ),
    CanonicalHarnessMetadata(
        slug="rexl3",
        adapters=("openai",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("rexl3-serve",),
        wrapper="/opt/vonk/bin/rexl3-serve",
    ),
    CanonicalHarnessMetadata(
        slug="diffusers",
        adapters=("image-job", "audio-job", "video-job", "artifact-job"),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("single", "distributed"),
        security_exceptions=(),
        executables=("diffusers-job", "diffusers"),
        wrapper="/opt/vonk/bin/diffusers-job",
    ),
    CanonicalHarnessMetadata(
        slug="vllm-omni",
        adapters=("video-job",),
        capability_requirements=("nvidia-gpu",),
        topology_modes=("distributed",),
        security_exceptions=("model.trust-remote-code",),
        executables=("vllm-omni-job", "vllm-omni"),
        wrapper="/opt/vonk/bin/vllm-omni-job",
    ),
    CanonicalHarnessMetadata(
        slug="comfyui",
        adapters=("image-job", "audio-job", "video-job", "artifact-job"),
        capability_requirements=("nvidia-gpu", "immutable-workflow"),
        topology_modes=("single",),
        security_exceptions=(),
        executables=("comfyui-job", "comfyui"),
        wrapper="/opt/vonk/bin/comfyui-job",
    ),
    CanonicalHarnessMetadata(
        slug="pytorch-pipeline",
        adapters=("image-job", "audio-job", "video-job", "mesh-job", "artifact-job"),
        capability_requirements=("nvidia-gpu", "signed-source-bundle"),
        topology_modes=("single",),
        security_exceptions=(),
        executables=("pytorch-pipeline", "pytorch"),
        wrapper="/opt/vonk/bin/pytorch-pipeline",
    ),
)

CANONICAL_HARNESS_BY_SLUG: Mapping[str, CanonicalHarnessMetadata] = MappingProxyType(
    {metadata.slug: metadata for metadata in CANONICAL_HARNESSES}
)


def canonical_harness(slug: str) -> CanonicalHarnessMetadata:
    """Resolve a built-in engine's immutable platform metadata."""

    try:
        return CANONICAL_HARNESS_BY_SLUG[slug]
    except KeyError as error:
        raise ValueError(f"unknown canonical harness: {slug}") from error


__all__ = [
    "CANONICAL_HARNESSES",
    "CANONICAL_HARNESS_BY_SLUG",
    "CanonicalHarnessMetadata",
    "canonical_harness",
]

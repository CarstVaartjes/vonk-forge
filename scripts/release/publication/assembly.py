"""Assemble one signed installer generation and its immutable publication plan."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from agent_package_source_publication import package_source
from nas_setup_wheel import validate_wheel

from cluster_profiles.runtime_identity import (
    contract_fingerprint,
    dependency_cutoff,
    verified_wheel_identity,
)
from publication.common import (
    INSTALLER_PUBLICATION_SCHEMA_VERSION,
    ROOT,
    SEMVER,
    SHA256,
    SOURCE_SHA,
    VERSION,
    PublicationError,
    _canonical,
    _install_object,
    _object_entry,
    _pairs,
    _record,
    _render_channel_endpoint,
    _safe_bytes,
    _sign,
    _signing_public_key,
    _validate_expiry,
    _validate_image,
    _validate_origin,
    _validate_platforms,
    _write,
)
from publication.manifest import SPARK_PLATFORMS
from vonk_agent_protocol.installer_release import (
    InstallerAcceptanceBaselineRelease,
    InstallerCandidateRelease,
)


@dataclass(frozen=True)
class _ReleaseInputs:
    channel: str
    version: str
    source_sha: str
    origin: str
    expires_at: int
    signing_key: Path
    signing_public_key: bytes
    images: dict[str, str]
    spark: dict[str, Path]
    packages: dict[str, Path]
    baseline_packages: dict[str, Path]
    baseline_version: str
    source_contents: dict[str, bytes]
    package_identities: dict[str, dict[str, str]]
    nas_wheel: bytes
    nas_setup_wheel: Path
    nas_payload: Path
    payload_content: bytes
    cli_wheel: bytes
    cli_wheel_path: Path
    exclude_newer: str


@dataclass(frozen=True)
class _PublishedRelease:
    key: str
    raw: bytes
    signature_key: str
    signature: bytes
    nas_bootstrap: bytes
    spark_bootstrap: bytes
    nas_key: str
    spark_key: str


@dataclass
class _ObjectWriter:
    objects: Path
    entries: list[dict[str, object]] = field(default_factory=list)

    def add(
        self,
        key: str,
        content: bytes,
        mode: int = 0o644,
        *,
        phase: str = "immutable",
    ) -> None:
        _install_object(self.objects, key, content, mode)
        self.entries.append(_object_entry(key, content, phase))


def _validate_agent_package(path: Path, version: str, architecture: str) -> None:
    environment = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PATH": "/usr/bin:/bin"}
    observed: dict[str, str] = {}
    for field_name in ("Package", "Version", "Architecture"):
        result = subprocess.run(
            ["/usr/bin/dpkg-deb", "--field", path, field_name],
            cwd=ROOT,
            env=environment,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            raise PublicationError("agent package metadata is invalid")
        observed[field_name] = result.stdout.strip()
    if observed != {
        "Package": "vonk-forge-agent",
        "Version": version,
        "Architecture": architecture,
    }:
        raise PublicationError("agent package metadata is inconsistent")


def _render_bootstrap(
    work: Path,
    kind: str,
    base_url: str,
    setups: dict[str, Path],
    payload: Path | None,
    packages: dict[str, Path] | None,
    *,
    output_name: str | None = None,
    exclude_newer: str | None = None,
) -> bytes:
    output = work / f"rendered-{output_name or kind}"
    command = [
        sys.executable,
        str(ROOT / "scripts/release/render-install-bootstrap"),
        "--kind",
        kind,
        "--base-url",
        base_url,
        "--output",
        str(output),
    ]
    for platform, path in sorted(setups.items()):
        command.extend(("--artifact", f"{platform}={path}"))
    if payload is not None:
        command.extend(("--payload", str(payload)))
    if exclude_newer is not None:
        command.extend(("--exclude-newer", exclude_newer))
    if packages is not None:
        for platform, path in sorted(packages.items()):
            command.extend(("--package", f"{platform}={path}"))
    result = subprocess.run(
        command, cwd=ROOT, text=True, capture_output=True, check=False, timeout=30
    )
    if result.returncode != 0:
        message = result.stderr.strip() or "bootstrap rendering failed"
        raise PublicationError(message)
    return _safe_bytes(output, f"rendered {kind} bootstrap", 64 * 1024)


def _validate_identity(
    channel: str, version: str, source_sha: str, images_source_sha: str
) -> None:
    if (
        VERSION.fullmatch(version) is None
        or SOURCE_SHA.fullmatch(source_sha) is None
        or SOURCE_SHA.fullmatch(images_source_sha) is None
    ):
        raise PublicationError("release identity is invalid")
    if channel == "stable" and SEMVER.fullmatch(version) is None:
        raise PublicationError("stable version is invalid")


def _read_spark_setups(spark: dict[str, Path]) -> dict[str, bytes]:
    return {
        f"spark:{platform}": _safe_bytes(path, f"Spark setup {platform}")
        for platform, path in spark.items()
    }


def _read_agent_package(
    platform: str,
    path: Path,
    version: str,
) -> tuple[dict[str, bytes], dict[str, str]]:
    architecture = platform.removeprefix("linux-")
    if path.name != f"vonk-forge-agent_{version}_{architecture}.deb":
        raise PublicationError(f"{platform} agent package filename is inconsistent")
    _validate_agent_package(path, version, architecture)
    signature = _safe_bytes(
        Path(f"{path}.host.sig"), f"agent package signature {platform}", 1024
    )
    try:
        signature_text = signature.decode("ascii").strip()
    except UnicodeDecodeError as error:
        raise PublicationError("agent package signature is invalid") from error
    if re.fullmatch(r"[0-9a-f]{128}", signature_text) is None:
        raise PublicationError("agent package signature is invalid")
    provenance_raw = _safe_bytes(
        path.with_suffix(".provenance.json"),
        f"agent package provenance {platform}",
        2 * 1024 * 1024,
    )
    try:
        provenance = json.loads(provenance_raw)
        build_digest = provenance["predicate"]["buildDefinition"]["externalParameters"][
            "build_digest"
        ]
        binary_digest = next(
            subject["digest"]["sha256"]
            for subject in provenance["subject"]
            if subject["name"] == "vonk-agent"
        )
    except (KeyError, StopIteration, TypeError, ValueError) as error:
        raise PublicationError("agent package provenance is invalid") from error
    if (
        re.fullmatch(r"sha256:[0-9a-f]{64}", build_digest) is None
        or SHA256.fullmatch(binary_digest) is None
    ):
        raise PublicationError("agent package provenance identity is invalid")
    contents = {
        f"package:{platform}": _safe_bytes(path, f"agent package {platform}"),
        f"package-signature:{platform}": signature,
        f"package-provenance:{platform}": provenance_raw,
    }
    identity = {
        "architecture": platform,
        "host_signature": signature_text,
        "package_version": version,
        "target_binary_digest": binary_digest,
        "target_build_digest": build_digest,
    }
    return contents, identity


def _read_agent_packages(
    packages: dict[str, Path], version: str
) -> tuple[dict[str, bytes], dict[str, dict[str, str]]]:
    contents: dict[str, bytes] = {}
    identities: dict[str, dict[str, str]] = {}
    for platform, path in packages.items():
        package_contents, identity = _read_agent_package(platform, path, version)
        contents.update(package_contents)
        identities[platform] = identity
    return contents, identities


def _read_baseline_package(platform: str, path: Path) -> tuple[str, bytes]:
    architecture = platform.removeprefix("linux-")
    prefix = "vonk-forge-agent_"
    suffix = f"_{architecture}.deb"
    baseline_version = (
        path.name.removeprefix(prefix).removesuffix(suffix)
        if path.name.startswith(prefix) and path.name.endswith(suffix)
        else ""
    )
    if VERSION.fullmatch(baseline_version) is None:
        raise PublicationError(
            f"{platform} acceptance baseline package filename is inconsistent"
        )
    _validate_agent_package(path, baseline_version, architecture)
    return baseline_version, _safe_bytes(
        path, f"acceptance baseline agent package {platform}"
    )


def _read_baseline_packages(
    baseline_packages: dict[str, Path], version: str
) -> tuple[str, dict[str, bytes]]:
    baseline_versions: set[str] = set()
    contents: dict[str, bytes] = {}
    for platform, path in baseline_packages.items():
        baseline_version, content = _read_baseline_package(platform, path)
        baseline_versions.add(baseline_version)
        contents[f"baseline-package:{platform}"] = content
    if len(baseline_versions) != 1:
        raise PublicationError("acceptance baseline package versions are inconsistent")
    baseline_version = baseline_versions.pop()
    ordering = subprocess.run(
        ["/usr/bin/dpkg", "--compare-versions", baseline_version, "lt", version],
        cwd=ROOT,
        env={"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PATH": "/usr/bin:/bin"},
        capture_output=True,
        timeout=30,
        check=False,
    )
    if ordering.returncode != 0:
        raise PublicationError("acceptance baseline package is not strictly older")
    return baseline_version, contents


def _read_cli_wheel(path: Path, source_sha: str, version: str) -> tuple[bytes, str]:
    cli_wheel = _safe_bytes(path, "CLI wheel")
    if not re.fullmatch(
        r"vonk_cluster_profiles-[0-9]+\.[0-9]+\.[0-9]+-py3-none-any[.]whl",
        path.name,
    ):
        raise PublicationError("CLI wheel filename is invalid")
    try:
        with zipfile.ZipFile(path) as archive:
            build_identity = verified_wheel_identity(
                archive, source_sha=source_sha, version=version
            )
            # One cutoff for both installers: the CLI build stamped it.
            exclude_newer = dependency_cutoff(archive)
        if exclude_newer is None:
            raise PublicationError("CLI wheel has no dependency cutoff")
        # Fingerprints need canonical projections, not checkout artifacts.
        wire = runpy.run_path(str(ROOT / "scripts/dev/export-agent-wire-schema"))[
            "export_schema"
        ]()
        # The document vonkctl ships, which both build identities stamp.
        control_schema = runpy.run_path(
            str(ROOT / "scripts/dev/generate-control-clients")
        )["cli_schema"]()
        if build_identity.control_contract_sha256 != contract_fingerprint(
            control_schema
        ):
            raise PublicationError(
                "CLI package API contract differs from release source"
            )
        if build_identity.worker_contract_sha256 != contract_fingerprint(wire):
            raise PublicationError(
                "CLI package worker contract differs from release source"
            )
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as error:
        raise PublicationError("CLI wheel is invalid") from error
    return cli_wheel, exclude_newer


def _parse_inputs(arguments: argparse.Namespace) -> _ReleaseInputs:
    channel = arguments.channel
    version = arguments.version
    source_sha = arguments.source_sha
    images_source_sha = arguments.images_source_sha
    _validate_identity(channel, version, source_sha, images_source_sha)
    origin = _validate_origin(arguments.origin)
    _validate_expiry(arguments.expires_at)
    signing_public_key = _signing_public_key(
        arguments.signing_key, arguments.signing_public_key
    )
    images = {
        "api": arguments.api_image,
        "worker": arguments.worker_image,
        "litellm": arguments.litellm_image,
    }
    for role, reference in images.items():
        _validate_image(reference, role)
    spark = _pairs(arguments.spark_setup, "Spark setup")
    packages = _pairs(arguments.agent_package, "agent package")
    baseline_packages = _pairs(
        arguments.agent_baseline_package, "acceptance baseline agent package"
    )
    _validate_platforms(spark, SPARK_PLATFORMS, "Spark setup")
    _validate_platforms(packages, SPARK_PLATFORMS, "agent package")
    _validate_platforms(
        baseline_packages,
        SPARK_PLATFORMS,
        "acceptance baseline agent package",
    )
    nas_wheel = _safe_bytes(
        arguments.nas_setup_wheel, "NAS setup wheel", 64 * 1024 * 1024
    )
    try:
        validate_wheel(arguments.nas_setup_wheel.name, nas_wheel)
    except ValueError as error:
        raise PublicationError(str(error)) from error
    source_contents = _read_spark_setups(spark)
    package_contents, package_identities = _read_agent_packages(packages, version)
    source_contents.update(package_contents)
    baseline_version, baseline_contents = _read_baseline_packages(
        baseline_packages, version
    )
    source_contents.update(baseline_contents)
    payload_content = _safe_bytes(arguments.nas_payload, "NAS payload")
    cli_wheel, exclude_newer = _read_cli_wheel(arguments.cli_wheel, source_sha, version)
    return _ReleaseInputs(
        channel=channel,
        version=version,
        source_sha=source_sha,
        origin=origin,
        expires_at=arguments.expires_at,
        signing_key=arguments.signing_key,
        signing_public_key=signing_public_key,
        images=images,
        spark=spark,
        packages=packages,
        baseline_packages=baseline_packages,
        baseline_version=baseline_version,
        source_contents=source_contents,
        package_identities=package_identities,
        nas_wheel=nas_wheel,
        nas_setup_wheel=arguments.nas_setup_wheel,
        nas_payload=arguments.nas_payload,
        payload_content=payload_content,
        cli_wheel=cli_wheel,
        cli_wheel_path=arguments.cli_wheel,
        exclude_newer=exclude_newer,
    )


def _write_package_sources(writer: _ObjectWriter, inputs: _ReleaseInputs) -> None:
    source_entries = [(path, inputs.version) for path in inputs.packages.values()] + [
        (path, inputs.baseline_version) for path in inputs.baseline_packages.values()
    ]
    published_sources: dict[str, bytes] = {}
    for source_path, source_version in source_entries:
        try:
            source = package_source(source_path, version=source_version)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            subprocess.SubprocessError,
        ) as error:
            raise PublicationError(
                "signed package source closure is invalid"
            ) from error
        source_key = source.object_key(inputs.channel)
        source_raw = _canonical(source.model_dump(mode="json"))
        if (
            source_key in published_sources
            and published_sources[source_key] != source_raw
        ):
            raise PublicationError("package source build identity is ambiguous")
        if source_key not in published_sources:
            writer.add(source_key, source_raw)
            package_object_key = source.package_url.removeprefix(
                "https://install.vonkforge.ai/"
            )
            writer.add(package_object_key, source_path.read_bytes())
            writer.add(
                f"{package_object_key}.host.sig",
                (source.package.package_signature + "\n").encode(),
            )
            published_sources[source_key] = source_raw


def _write_candidate_artifacts(
    writer: _ObjectWriter, inputs: _ReleaseInputs, immutable_prefix: str
) -> dict[str, dict[str, object]]:
    release_artifacts: dict[str, dict[str, object]] = {}
    nas_wheel_key = f"{immutable_prefix}/nas/current/{inputs.nas_setup_wheel.name}"
    writer.add(nas_wheel_key, inputs.nas_wheel)
    release_artifacts["nas-setup-wheel"] = {
        "path": nas_wheel_key,
        **_record(inputs.nas_wheel),
    }
    cli_key = f"{immutable_prefix}/cli/{inputs.cli_wheel_path.name}"
    writer.add(cli_key, inputs.cli_wheel)
    release_artifacts["cli-wheel"] = {
        "path": cli_key,
        **_record(inputs.cli_wheel),
    }
    payload_key = f"{immutable_prefix}/nas/current/payload.json"
    writer.add(payload_key, inputs.payload_content)
    release_artifacts["nas-payload"] = {
        "path": payload_key,
        **_record(inputs.payload_content),
    }
    for platform in SPARK_PLATFORMS:
        _write_spark_artifact(
            writer,
            inputs,
            release_artifacts,
            immutable_prefix,
            platform,
            package_key_name=f"package:{platform}",
            include_identity=True,
        )
    return release_artifacts


def _write_spark_artifact(
    writer: _ObjectWriter,
    inputs: _ReleaseInputs,
    artifacts: dict[str, dict[str, object]],
    immutable_prefix: str,
    platform: str,
    *,
    package_key_name: str,
    include_identity: bool,
) -> None:
    setup_key = f"{immutable_prefix}/spark/current/{platform}/vonk-spark-setup"
    setup_content = inputs.source_contents[f"spark:{platform}"]
    writer.add(setup_key, setup_content, 0o755)
    artifacts[f"spark-setup-{platform}"] = {
        "path": setup_key,
        **_record(setup_content),
    }
    setup_signature_key = f"{setup_key}.sig"
    setup_signature = _sign(inputs.signing_key, setup_content).encode("ascii") + b"\n"
    writer.add(setup_signature_key, setup_signature)
    artifacts[f"spark-setup-signature-{platform}"] = {
        "path": setup_signature_key,
        **_record(setup_signature),
    }
    package_key = f"{immutable_prefix}/spark/current/{platform}/vonk-forge-agent.deb"
    package_content = inputs.source_contents[package_key_name]
    writer.add(package_key, package_content)
    package_record: dict[str, object] = {
        "path": package_key,
        **_record(package_content),
    }
    if include_identity:
        package_record = {
            **package_record,
            **inputs.package_identities[platform],
        }
    artifacts[f"agent-package-{platform}"] = package_record
    if include_identity:
        package_signature_key = f"{package_key}.host.sig"
        package_signature = inputs.source_contents[f"package-signature:{platform}"]
        writer.add(package_signature_key, package_signature)
        artifacts[f"agent-package-signature-{platform}"] = {
            "path": package_signature_key,
            **_record(package_signature),
        }


def _write_baseline_release(
    writer: _ObjectWriter,
    inputs: _ReleaseInputs,
    release_artifacts: dict[str, dict[str, object]],
    generation: str,
    immutable_prefix: str,
    base_url: str,
    temporary: Path,
) -> None:
    baseline_prefix = f"{immutable_prefix}/acceptance-baseline"
    # The baseline changes only the agent package; its Controller and
    # observer consume the same exact wheel-bundled contract as the candidate.
    baseline_artifacts = {"cli-wheel": release_artifacts["cli-wheel"]}
    for platform in SPARK_PLATFORMS:
        baseline_package_prefix = f"{baseline_prefix}/spark/current/{platform}"
        setup_key = f"{baseline_package_prefix}/vonk-spark-setup"
        setup_content = inputs.source_contents[f"spark:{platform}"]
        writer.add(setup_key, setup_content, 0o755)
        baseline_artifacts[f"spark-setup-{platform}"] = {
            "path": setup_key,
            **_record(setup_content),
        }
        setup_signature_key = f"{setup_key}.sig"
        setup_signature = (
            _sign(inputs.signing_key, setup_content).encode("ascii") + b"\n"
        )
        writer.add(setup_signature_key, setup_signature)
        baseline_artifacts[f"spark-setup-signature-{platform}"] = {
            "path": setup_signature_key,
            **_record(setup_signature),
        }
        package_key = f"{baseline_package_prefix}/vonk-forge-agent.deb"
        package_content = inputs.source_contents[f"baseline-package:{platform}"]
        writer.add(package_key, package_content)
        baseline_artifacts[f"agent-package-{platform}"] = {
            "path": package_key,
            **_record(package_content),
        }
    baseline_bootstrap = _render_bootstrap(
        temporary,
        "spark",
        f"{base_url}/acceptance-baseline",
        inputs.spark,
        None,
        inputs.baseline_packages,
        output_name="spark-acceptance-baseline",
    )
    baseline_bootstrap_key = f"{baseline_prefix}/bootstraps/spark"
    writer.add(baseline_bootstrap_key, baseline_bootstrap, 0o755)
    baseline_release = InstallerAcceptanceBaselineRelease.model_validate(
        {
            "acceptance_only": True,
            "artifacts": baseline_artifacts,
            "bootstraps": {
                "spark": {
                    "path": baseline_bootstrap_key,
                    **_record(baseline_bootstrap),
                }
            },
            "channel": inputs.channel,
            "generation": generation,
            "images": inputs.images,
            "schema_version": INSTALLER_PUBLICATION_SCHEMA_VERSION,
            "source_sha": inputs.source_sha,
            "version": inputs.baseline_version,
        }
    ).model_dump(mode="json", by_alias=True)
    baseline_release_raw = _canonical(baseline_release)
    baseline_release_key = f"{baseline_prefix}/release.json"
    writer.add(baseline_release_key, baseline_release_raw)
    baseline_release_signature = (
        _sign(inputs.signing_key, baseline_release_raw).encode("ascii") + b"\n"
    )
    writer.add(f"{baseline_prefix}/release.sig", baseline_release_signature)


def _write_candidate_release(
    writer: _ObjectWriter,
    inputs: _ReleaseInputs,
    release_artifacts: dict[str, dict[str, object]],
    generation: str,
    immutable_prefix: str,
    base_url: str,
    temporary: Path,
) -> _PublishedRelease:
    nas_bootstrap = _render_bootstrap(
        temporary,
        "nas",
        base_url,
        {"wheel": inputs.nas_setup_wheel},
        inputs.nas_payload,
        None,
        exclude_newer=inputs.exclude_newer,
    )
    spark_bootstrap = _render_bootstrap(
        temporary, "spark", base_url, inputs.spark, None, inputs.packages
    )
    immutable_nas = f"{immutable_prefix}/bootstraps/nas"
    immutable_spark = f"{immutable_prefix}/bootstraps/spark"
    writer.add(immutable_nas, nas_bootstrap, 0o755)
    writer.add(immutable_spark, spark_bootstrap, 0o755)
    release = InstallerCandidateRelease.model_validate(
        {
            "artifacts": release_artifacts,
            "bootstraps": {
                "nas": {"path": immutable_nas, **_record(nas_bootstrap)},
                "spark": {"path": immutable_spark, **_record(spark_bootstrap)},
            },
            "channel": inputs.channel,
            "generation": generation,
            "images": inputs.images,
            "schema_version": INSTALLER_PUBLICATION_SCHEMA_VERSION,
            "source_sha": inputs.source_sha,
            "version": inputs.version,
        }
    ).model_dump(mode="json", by_alias=True)
    release_raw = _canonical(release)
    release_key = f"{immutable_prefix}/release.json"
    writer.add(release_key, release_raw)
    release_signature = _sign(inputs.signing_key, release_raw).encode("ascii") + b"\n"
    release_signature_key = f"{immutable_prefix}/release.sig"
    writer.add(release_signature_key, release_signature)
    return _PublishedRelease(
        key=release_key,
        raw=release_raw,
        signature_key=release_signature_key,
        signature=release_signature,
        nas_bootstrap=nas_bootstrap,
        spark_bootstrap=spark_bootstrap,
        nas_key=immutable_nas,
        spark_key=immutable_spark,
    )


def _write_endpoints(writer: _ObjectWriter, inputs: _ReleaseInputs) -> None:
    endpoint_prefix = "" if inputs.channel == "stable" else f"{inputs.channel}/"
    endpoints = {
        f"{endpoint_prefix}nas": _render_channel_endpoint(
            "nas", inputs.channel, inputs.origin, inputs.signing_public_key
        ),
        f"{endpoint_prefix}spark": _render_channel_endpoint(
            "spark", inputs.channel, inputs.origin, inputs.signing_public_key
        ),
        f"{endpoint_prefix}vonkctl": _render_channel_endpoint(
            "cli", inputs.channel, inputs.origin, inputs.signing_public_key
        ),
    }
    for key, content in sorted(endpoints.items()):
        writer.add(key, content, 0o755, phase="endpoint")


def _write_pointer(
    writer: _ObjectWriter,
    inputs: _ReleaseInputs,
    release: _PublishedRelease,
    generation: str,
) -> None:
    claims = "".join(
        (
            f"schema_version={INSTALLER_PUBLICATION_SCHEMA_VERSION}\n",
            f"channel={inputs.channel}\n",
            f"generation={generation}\n",
            f"version={inputs.version}\n",
            f"source_sha={inputs.source_sha}\n",
            f"expires_at={inputs.expires_at}\n",
            f"release_path={release.key}\n",
            f"release_sha256={hashlib.sha256(release.raw).hexdigest()}\n",
            f"release_signature_path={release.signature_key}\n",
            f"release_signature_sha256={hashlib.sha256(release.signature).hexdigest()}\n",
            f"nas_path={release.nas_key}\n",
            f"nas_sha256={hashlib.sha256(release.nas_bootstrap).hexdigest()}\n",
            f"spark_path={release.spark_key}\n",
            f"spark_sha256={hashlib.sha256(release.spark_bootstrap).hexdigest()}\n",
        )
    ).encode("ascii")
    pointer_raw = claims + f"signature={_sign(inputs.signing_key, claims)}\n".encode()
    pointer_key = f"artifacts/{inputs.channel}/current.manifest"
    writer.add(pointer_key, pointer_raw, phase="pointer")


def _release_identity(inputs: _ReleaseInputs) -> dict[str, object]:
    return {
        "artifacts": {
            name: _record(content)
            for name, content in sorted(inputs.source_contents.items())
        },
        "channel": inputs.channel,
        "baseline_version": inputs.baseline_version,
        "images": inputs.images,
        "nas_payload": _record(inputs.payload_content),
        "nas_setup_wheel": _record(inputs.nas_wheel),
        "cli_wheel": _record(inputs.cli_wheel),
        "schema_version": INSTALLER_PUBLICATION_SCHEMA_VERSION,
        "source_sha": inputs.source_sha,
        "version": inputs.version,
    }


def assemble(arguments: argparse.Namespace) -> str:
    inputs = _parse_inputs(arguments)
    generation = hashlib.sha256(_canonical(_release_identity(inputs))).hexdigest()
    immutable_prefix = f"artifacts/{inputs.channel}/releases/{generation}"
    base_url = f"{inputs.origin}/{immutable_prefix}"

    output = arguments.output
    if output.exists() or output.is_symlink():
        raise PublicationError("output already exists or is unsafe")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".install-release-", dir=output.parent))
    try:
        objects = temporary / "objects"
        objects.mkdir(mode=0o755)
        writer = _ObjectWriter(objects)
        _write_package_sources(writer, inputs)
        release_artifacts = _write_candidate_artifacts(writer, inputs, immutable_prefix)
        _write_baseline_release(
            writer,
            inputs,
            release_artifacts,
            generation,
            immutable_prefix,
            base_url,
            temporary,
        )
        release = _write_candidate_release(
            writer,
            inputs,
            release_artifacts,
            generation,
            immutable_prefix,
            base_url,
            temporary,
        )
        _write_endpoints(writer, inputs)
        _write_pointer(writer, inputs, release, generation)
        plan = {
            "channel": inputs.channel,
            "generation": generation,
            "objects": writer.entries,
            "public_key_sha256": hashlib.sha256(inputs.signing_public_key).hexdigest(),
            "schema_version": INSTALLER_PUBLICATION_SCHEMA_VERSION,
            "source_sha": inputs.source_sha,
            "version": inputs.version,
        }
        _write(temporary / "publication-plan.json", _canonical(plan))
        _write(temporary / "channel-public-key.pem", inputs.signing_public_key)
        temporary.replace(output)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return generation

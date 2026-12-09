"""Assemble one signed installer generation and load its publication plan."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from nas_setup_wheel import validate_wheel

from publication.common import (
    INSTALLER_PUBLICATION_SCHEMA_VERSION,
    KEY,
    MAX_ARTIFACT_BYTES,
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
    _safe_json,
    _sign,
    _signing_public_key,
    _validate_expiry,
    _validate_image,
    _validate_origin,
    _validate_platforms,
    _verify_signature,
    _write,
)

SPARK_PLATFORMS = ("linux-arm64",)

PHASE_ORDER = {"immutable": 0, "endpoint": 1, "pointer": 2}


def _validate_agent_package(path: Path, version: str, architecture: str) -> None:
    environment = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "PATH": "/usr/bin:/bin"}
    observed: dict[str, str] = {}
    for field in ("Package", "Version", "Architecture"):
        result = subprocess.run(
            ["/usr/bin/dpkg-deb", "--field", path, field],
            cwd=ROOT,
            env=environment,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            raise PublicationError("agent package metadata is invalid")
        observed[field] = result.stdout.strip()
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


def assemble(arguments: argparse.Namespace) -> str:
    from vonk_agent_protocol.installer_release import (  # noqa: PLC0415 -- serves a stdlib-only lane; the project import must stay call-time
        InstallerAcceptanceBaselineRelease,
        InstallerCandidateRelease,
    )

    channel = arguments.channel
    version = arguments.version
    source_sha = arguments.source_sha
    images_source_sha = arguments.images_source_sha
    if (
        VERSION.fullmatch(version) is None
        or SOURCE_SHA.fullmatch(source_sha) is None
        or SOURCE_SHA.fullmatch(images_source_sha) is None
    ):
        raise PublicationError("release identity is invalid")
    if channel == "stable" and SEMVER.fullmatch(version) is None:
        raise PublicationError("stable version is invalid")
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
    source_contents: dict[str, bytes] = {}
    package_identities: dict[str, dict[str, str]] = {}
    nas_wheel = _safe_bytes(
        arguments.nas_setup_wheel, "NAS setup wheel", 64 * 1024 * 1024
    )

    try:
        validate_wheel(arguments.nas_setup_wheel.name, nas_wheel)
    except ValueError as error:
        raise PublicationError(str(error)) from error
    for platform, path in spark.items():
        source_contents[f"spark:{platform}"] = _safe_bytes(
            path, f"Spark setup {platform}"
        )
    for platform, path in packages.items():
        architecture = platform.removeprefix("linux-")
        if path.name != f"vonk-forge-agent_{version}_{architecture}.deb":
            raise PublicationError(f"{platform} agent package filename is inconsistent")
        _validate_agent_package(path, version, architecture)
        source_contents[f"package:{platform}"] = _safe_bytes(
            path, f"agent package {platform}"
        )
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
            build_digest = provenance["predicate"]["buildDefinition"][
                "externalParameters"
            ]["build_digest"]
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
        source_contents[f"package-signature:{platform}"] = signature
        source_contents[f"package-provenance:{platform}"] = provenance_raw
        package_identities[platform] = {
            "architecture": platform,
            "host_signature": signature_text,
            "package_version": version,
            "target_binary_digest": binary_digest,
            "target_build_digest": build_digest,
        }
    baseline_versions: set[str] = set()
    for platform, path in baseline_packages.items():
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
        baseline_versions.add(baseline_version)
        source_contents[f"baseline-package:{platform}"] = _safe_bytes(
            path, f"acceptance baseline agent package {platform}"
        )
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
    payload_content = _safe_bytes(arguments.nas_payload, "NAS payload")
    cli_wheel = _safe_bytes(arguments.cli_wheel, "CLI wheel")
    if not re.fullmatch(
        r"vonk_cluster_profiles-[0-9]+\.[0-9]+\.[0-9]+-py3-none-any[.]whl",
        arguments.cli_wheel.name,
    ):
        raise PublicationError("CLI wheel filename is invalid")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
        from cluster_profiles.runtime_identity import (  # noqa: PLC0415 -- serves a stdlib-only lane; the project import must stay call-time
            contract_fingerprint,
            dependency_cutoff,
            verified_wheel_identity,
        )

        with zipfile.ZipFile(arguments.cli_wheel) as archive:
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
    identity = {
        "artifacts": {
            name: _record(content) for name, content in sorted(source_contents.items())
        },
        "channel": channel,
        "baseline_version": baseline_version,
        "images": images,
        "nas_payload": _record(payload_content),
        "nas_setup_wheel": _record(nas_wheel),
        "cli_wheel": _record(cli_wheel),
        "schema_version": INSTALLER_PUBLICATION_SCHEMA_VERSION,
        "source_sha": source_sha,
        "version": version,
    }
    generation = hashlib.sha256(_canonical(identity)).hexdigest()
    immutable_prefix = f"artifacts/{channel}/releases/{generation}"
    base_url = f"{origin}/{immutable_prefix}"

    output = arguments.output
    if output.exists() or output.is_symlink():
        raise PublicationError("output already exists or is unsafe")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".install-release-", dir=output.parent))
    try:
        objects = temporary / "objects"
        objects.mkdir(mode=0o755)
        entries: list[dict[str, object]] = []
        release_artifacts: dict[str, dict[str, object]] = {}

        def add_immutable(key: str, content: bytes, mode: int = 0o644) -> None:
            _install_object(objects, key, content, mode)
            entries.append(_object_entry(key, content, "immutable"))

        from agent_package_source_publication import (  # noqa: PLC0415 -- serves a stdlib-only lane; the project import must stay call-time
            package_source,
        )

        source_entries = [(path, version) for path in packages.values()] + [
            (path, baseline_version) for path in baseline_packages.values()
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
            source_key = source.object_key(channel)
            source_raw = _canonical(source.model_dump(mode="json"))
            if (
                source_key in published_sources
                and published_sources[source_key] != source_raw
            ):
                raise PublicationError("package source build identity is ambiguous")
            if source_key not in published_sources:
                add_immutable(source_key, source_raw)
                package_object_key = source.package_url.removeprefix(
                    "https://install.vonkforge.ai/"
                )
                add_immutable(package_object_key, source_path.read_bytes())
                add_immutable(
                    f"{package_object_key}.host.sig",
                    (source.package.package_signature + "\n").encode(),
                )
                published_sources[source_key] = source_raw

        nas_wheel_key = (
            f"{immutable_prefix}/nas/current/{arguments.nas_setup_wheel.name}"
        )
        add_immutable(nas_wheel_key, nas_wheel)
        release_artifacts["nas-setup-wheel"] = {
            "path": nas_wheel_key,
            **_record(nas_wheel),
        }
        cli_key = f"{immutable_prefix}/cli/{arguments.cli_wheel.name}"
        add_immutable(cli_key, cli_wheel)
        release_artifacts["cli-wheel"] = {"path": cli_key, **_record(cli_wheel)}
        payload_key = f"{immutable_prefix}/nas/current/payload.json"
        add_immutable(payload_key, payload_content)
        release_artifacts["nas-payload"] = {
            "path": payload_key,
            **_record(payload_content),
        }
        for platform in SPARK_PLATFORMS:
            setup_key = f"{immutable_prefix}/spark/current/{platform}/vonk-spark-setup"
            setup_content = source_contents[f"spark:{platform}"]
            add_immutable(setup_key, setup_content, 0o755)
            release_artifacts[f"spark-setup-{platform}"] = {
                "path": setup_key,
                **_record(setup_content),
            }
            setup_signature_key = f"{setup_key}.sig"
            setup_signature = (
                _sign(arguments.signing_key, setup_content).encode("ascii") + b"\n"
            )
            add_immutable(setup_signature_key, setup_signature)
            release_artifacts[f"spark-setup-signature-{platform}"] = {
                "path": setup_signature_key,
                **_record(setup_signature),
            }
            package_key = (
                f"{immutable_prefix}/spark/current/{platform}/vonk-forge-agent.deb"
            )
            package_content = source_contents[f"package:{platform}"]
            add_immutable(package_key, package_content)
            release_artifacts[f"agent-package-{platform}"] = {
                "path": package_key,
                **package_identities[platform],
                **_record(package_content),
            }
            package_signature_key = f"{package_key}.host.sig"
            package_signature = source_contents[f"package-signature:{platform}"]
            add_immutable(package_signature_key, package_signature)
            release_artifacts[f"agent-package-signature-{platform}"] = {
                "path": package_signature_key,
                **_record(package_signature),
            }

        baseline_prefix = f"{immutable_prefix}/acceptance-baseline"
        # The baseline changes only the agent package; its Controller and
        # observer consume the same exact wheel-bundled contract as the candidate.
        baseline_artifacts = {"cli-wheel": release_artifacts["cli-wheel"]}
        for platform in SPARK_PLATFORMS:
            setup_key = f"{baseline_prefix}/spark/current/{platform}/vonk-spark-setup"
            setup_content = source_contents[f"spark:{platform}"]
            add_immutable(setup_key, setup_content, 0o755)
            baseline_artifacts[f"spark-setup-{platform}"] = {
                "path": setup_key,
                **_record(setup_content),
            }
            setup_signature_key = f"{setup_key}.sig"
            setup_signature = (
                _sign(arguments.signing_key, setup_content).encode("ascii") + b"\n"
            )
            add_immutable(setup_signature_key, setup_signature)
            baseline_artifacts[f"spark-setup-signature-{platform}"] = {
                "path": setup_signature_key,
                **_record(setup_signature),
            }
            package_key = (
                f"{baseline_prefix}/spark/current/{platform}/vonk-forge-agent.deb"
            )
            package_content = source_contents[f"baseline-package:{platform}"]
            add_immutable(package_key, package_content)
            baseline_artifacts[f"agent-package-{platform}"] = {
                "path": package_key,
                **_record(package_content),
            }
        baseline_bootstrap = _render_bootstrap(
            temporary,
            "spark",
            f"{base_url}/acceptance-baseline",
            spark,
            None,
            baseline_packages,
            output_name="spark-acceptance-baseline",
        )
        baseline_bootstrap_key = f"{baseline_prefix}/bootstraps/spark"
        add_immutable(baseline_bootstrap_key, baseline_bootstrap, 0o755)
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
                "channel": channel,
                "generation": generation,
                "images": images,
                "schema_version": INSTALLER_PUBLICATION_SCHEMA_VERSION,
                "source_sha": source_sha,
                "version": baseline_version,
            }
        ).model_dump(mode="json", by_alias=True)
        baseline_release_raw = _canonical(baseline_release)
        baseline_release_key = f"{baseline_prefix}/release.json"
        add_immutable(baseline_release_key, baseline_release_raw)
        baseline_release_signature = (
            _sign(arguments.signing_key, baseline_release_raw).encode("ascii") + b"\n"
        )
        add_immutable(f"{baseline_prefix}/release.sig", baseline_release_signature)

        nas_bootstrap = _render_bootstrap(
            temporary,
            "nas",
            base_url,
            {"wheel": arguments.nas_setup_wheel},
            arguments.nas_payload,
            None,
            exclude_newer=exclude_newer,
        )
        spark_bootstrap = _render_bootstrap(
            temporary, "spark", base_url, spark, None, packages
        )
        immutable_nas = f"{immutable_prefix}/bootstraps/nas"
        immutable_spark = f"{immutable_prefix}/bootstraps/spark"
        add_immutable(immutable_nas, nas_bootstrap, 0o755)
        add_immutable(immutable_spark, spark_bootstrap, 0o755)
        release = InstallerCandidateRelease.model_validate(
            {
                "artifacts": release_artifacts,
                "bootstraps": {
                    "nas": {"path": immutable_nas, **_record(nas_bootstrap)},
                    "spark": {"path": immutable_spark, **_record(spark_bootstrap)},
                },
                "channel": channel,
                "generation": generation,
                "images": images,
                "schema_version": INSTALLER_PUBLICATION_SCHEMA_VERSION,
                "source_sha": source_sha,
                "version": version,
            }
        ).model_dump(mode="json", by_alias=True)
        release_raw = _canonical(release)
        release_key = f"{immutable_prefix}/release.json"
        add_immutable(release_key, release_raw)
        release_signature = (
            _sign(arguments.signing_key, release_raw).encode("ascii") + b"\n"
        )
        release_signature_key = f"{immutable_prefix}/release.sig"
        add_immutable(release_signature_key, release_signature)

        endpoint_prefix = "" if channel == "stable" else f"{channel}/"
        endpoints = {
            f"{endpoint_prefix}nas": _render_channel_endpoint(
                "nas", channel, origin, signing_public_key
            ),
            f"{endpoint_prefix}spark": _render_channel_endpoint(
                "spark", channel, origin, signing_public_key
            ),
            f"{endpoint_prefix}vonkctl": _render_channel_endpoint(
                "cli", channel, origin, signing_public_key
            ),
        }
        for key, content in sorted(endpoints.items()):
            _install_object(objects, key, content, 0o755)
            entries.append(_object_entry(key, content, "endpoint"))
        claims = "".join(
            (
                f"schema_version={INSTALLER_PUBLICATION_SCHEMA_VERSION}\n",
                f"channel={channel}\n",
                f"generation={generation}\n",
                f"version={version}\n",
                f"source_sha={source_sha}\n",
                f"expires_at={arguments.expires_at}\n",
                f"release_path={release_key}\n",
                f"release_sha256={hashlib.sha256(release_raw).hexdigest()}\n",
                f"release_signature_path={release_signature_key}\n",
                f"release_signature_sha256={hashlib.sha256(release_signature).hexdigest()}\n",
                f"nas_path={immutable_nas}\n",
                f"nas_sha256={hashlib.sha256(nas_bootstrap).hexdigest()}\n",
                f"spark_path={immutable_spark}\n",
                f"spark_sha256={hashlib.sha256(spark_bootstrap).hexdigest()}\n",
            )
        ).encode("ascii")
        pointer_raw = (
            claims + f"signature={_sign(arguments.signing_key, claims)}\n".encode()
        )
        pointer_key = f"artifacts/{channel}/current.manifest"
        _install_object(objects, pointer_key, pointer_raw)
        entries.append(_object_entry(pointer_key, pointer_raw, "pointer"))
        plan = {
            "channel": channel,
            "generation": generation,
            "objects": entries,
            "public_key_sha256": hashlib.sha256(signing_public_key).hexdigest(),
            "schema_version": INSTALLER_PUBLICATION_SCHEMA_VERSION,
            "source_sha": source_sha,
            "version": version,
        }
        _write(temporary / "publication-plan.json", _canonical(plan))
        _write(temporary / "channel-public-key.pem", signing_public_key)
        temporary.replace(output)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return generation


def _load_plan(
    bundle: Path,
) -> tuple[dict[str, Any], list[tuple[dict[str, Any], Path]], bytes]:
    plan = _safe_json(bundle / "publication-plan.json", "publication plan")
    if (
        set(plan)
        != {
            "channel",
            "generation",
            "objects",
            "public_key_sha256",
            "schema_version",
            "source_sha",
            "version",
        }
        or plan.get("schema_version") != INSTALLER_PUBLICATION_SCHEMA_VERSION
    ):
        raise PublicationError("publication plan is invalid")
    if (
        plan.get("channel") not in {"dev", "stable"}
        or SHA256.fullmatch(str(plan.get("generation", ""))) is None
        or SHA256.fullmatch(str(plan.get("public_key_sha256", ""))) is None
        or SOURCE_SHA.fullmatch(str(plan.get("source_sha", ""))) is None
        or VERSION.fullmatch(str(plan.get("version", ""))) is None
    ):
        raise PublicationError("publication plan is invalid")
    raw_entries = plan.get("objects")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise PublicationError("publication plan is invalid")
    validated: list[tuple[dict[str, Any], Path]] = []
    previous = -1
    keys: set[str] = set()
    for entry in raw_entries:
        if not isinstance(entry, dict) or set(entry) != {
            "key",
            "phase",
            "sha256",
            "size",
        }:
            raise PublicationError("publication plan is invalid")
        key = entry.get("key")
        phase = entry.get("phase")
        digest = entry.get("sha256")
        size = entry.get("size")
        if (
            not isinstance(key, str)
            or KEY.fullmatch(key) is None
            or key in keys
            or phase not in PHASE_ORDER
            or SHA256.fullmatch(str(digest)) is None
            or not isinstance(size, int)
            or not 0 < size <= MAX_ARTIFACT_BYTES
            or PHASE_ORDER[phase] < previous
        ):
            raise PublicationError("publication plan is invalid")
        keys.add(key)
        previous = PHASE_ORDER[phase]
        path = bundle / "objects" / key
        content = _safe_bytes(path, f"publication object {key}")
        if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
            raise PublicationError("publication object digest does not match the plan")
        validated.append((entry, path))
    if (
        validated[-1][0]["phase"] != "pointer"
        or sum(entry["phase"] == "pointer" for entry, _ in validated) != 1
    ):
        raise PublicationError("publication pointer is not final")
    public_key = _safe_bytes(
        bundle / "channel-public-key.pem", "channel public key", 16 * 1024
    )
    if hashlib.sha256(public_key).hexdigest() != plan["public_key_sha256"]:
        raise PublicationError("channel public key does not match the plan")
    manifest_entry, manifest_path = validated[-1]
    manifest = _parse_channel_manifest(
        _safe_bytes(manifest_path, "current channel manifest", 64 * 1024),
        public_key,
    )
    if (
        manifest["channel"] != plan["channel"]
        or manifest["generation"] != plan["generation"]
        or manifest["version"] != plan["version"]
        or manifest_entry["key"] != f"artifacts/{plan['channel']}/current.manifest"
    ):
        raise PublicationError("current channel manifest does not match the plan")
    return plan, validated, public_key


def _parse_channel_manifest(raw: bytes, public_key: bytes) -> dict[str, str]:
    lines = raw.splitlines(keepends=True)
    if len(lines) != 15 or not all(line.endswith(b"\n") for line in lines):
        raise PublicationError("current channel manifest is invalid")
    claims = b"".join(lines[:14])
    try:
        signature_line = lines[14].decode("ascii").strip()
        signature = base64.b64decode(
            signature_line.removeprefix("signature="), validate=True
        )
    except (UnicodeDecodeError, ValueError) as error:
        raise PublicationError(
            "current channel manifest signature is invalid"
        ) from error
    if not signature_line.startswith("signature=") or not signature:
        raise PublicationError("current channel manifest signature is invalid")
    _verify_signature(public_key, claims, signature, "current channel manifest")
    names = (
        "schema_version",
        "channel",
        "generation",
        "version",
        "source_sha",
        "expires_at",
        "release_path",
        "release_sha256",
        "release_signature_path",
        "release_signature_sha256",
        "nas_path",
        "nas_sha256",
        "spark_path",
        "spark_sha256",
    )
    values: dict[str, str] = {}
    for expected, line in zip(names, lines[:14], strict=True):
        try:
            name, value = line.decode("ascii").rstrip("\n").split("=", 1)
        except (UnicodeDecodeError, ValueError) as error:
            raise PublicationError("current channel manifest is invalid") from error
        if name != expected or not value:
            raise PublicationError("current channel manifest is invalid")
        values[name] = value
    if (
        values["schema_version"] != str(INSTALLER_PUBLICATION_SCHEMA_VERSION)
        or values["channel"] not in {"dev", "stable"}
        or SHA256.fullmatch(values["generation"]) is None
        or SOURCE_SHA.fullmatch(values["source_sha"]) is None
        or VERSION.fullmatch(values["version"]) is None
        or not values["expires_at"].isdigit()
        or any(
            SHA256.fullmatch(values[name]) is None
            for name in (
                "release_sha256",
                "release_signature_sha256",
                "nas_sha256",
                "spark_sha256",
            )
        )
    ):
        raise PublicationError("current channel manifest is invalid")
    return values

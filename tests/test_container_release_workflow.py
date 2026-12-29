import hashlib
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any, TypedDict

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/stable-release.yml"
CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
DEV_WORKFLOW = ROOT / ".github/workflows/dev-images.yml"
INSTALLER_WORKFLOW = ROOT / ".github/workflows/installer-publication.yml"
APT_WORKFLOW = ROOT / ".github/actions/agent-apt-publish/action.yml"
ALLOWED_SIGNERS = ROOT / ".github/release-allowed-signers"


def _pinned(action: str) -> str:
    """An action reference pinned to a full commit SHA (Dependabot bumps it)."""

    return re.escape(action) + r"@[0-9a-f]{40}\b(?: # v[0-9.]+)?"


def workflow() -> str:
    return WORKFLOW.read_text()


def job(job_name: str, path: Path = WORKFLOW) -> str:
    lines = path.read_text().splitlines()
    job_start = lines.index(f"  {job_name}:") + 1
    job_lines: list[str] = []
    for line in lines[job_start:]:
        if re.fullmatch(r"  [a-zA-Z0-9_-]+:", line):
            break
        job_lines.append(line)
    return "\n".join(job_lines)


def workflow_step(job_name: str, step_name: str) -> str:
    lines = job(job_name).splitlines()
    step_start = lines.index(f"      - name: {step_name}")
    step_lines: list[str] = []
    for line in lines[step_start:]:
        if line.startswith("      - name: ") and step_lines:
            break
        step_lines.append(line)
    return "\n".join(step_lines)


def installer_workflow() -> str:
    return INSTALLER_WORKFLOW.read_text()


def installer_job(job_name: str) -> str:
    lines = installer_workflow().splitlines()
    job_start = lines.index(f"  {job_name}:") + 1
    job_lines: list[str] = []
    for line in lines[job_start:]:
        if re.fullmatch(r"  [a-zA-Z0-9_-]+:", line):
            break
        job_lines.append(line)
    return "\n".join(job_lines)


def installer_step(job_name: str, step_name: str) -> str:
    lines = installer_job(job_name).splitlines()
    step_start = lines.index(f"      - name: {step_name}")
    step_lines: list[str] = []
    for line in lines[step_start:]:
        if line.startswith("      - name: ") and step_lines:
            break
        step_lines.append(line)
    return "\n".join(step_lines)


def step_run(job_name: str, step_name: str) -> str:
    lines = workflow_step(job_name, step_name).splitlines()
    run_start = lines.index("        run: |") + 1
    run_lines: list[str] = []
    for line in lines[run_start:]:
        if line and not line.startswith("          "):
            break
        run_lines.append(line[10:] if line else "")
    return "\n".join(run_lines)


def step_block(job_name: str, step_name: str, key: str) -> list[str]:
    lines = workflow_step(job_name, step_name).splitlines()
    block_start = lines.index(f"          {key}: |") + 1
    block_lines: list[str] = []
    for line in lines[block_start:]:
        if line and not line.startswith("            "):
            break
        block_lines.append(line[12:] if line else "")
    return block_lines


def development_step_run(step_name: str) -> str:
    lines = DEV_WORKFLOW.read_text().splitlines()
    step_start = lines.index(f"      - name: {step_name}")
    run_start = lines.index("        run: |", step_start) + 1
    run_lines: list[str] = []
    for line in lines[run_start:]:
        if line and not line.startswith("          "):
            break
        run_lines.append(line[10:] if line else "")
    return "\n".join(run_lines)


class _WorkflowStep(TypedDict):
    name: str
    parallel: list[_WorkflowStep]


class _WorkflowJob(TypedDict):
    steps: list[_WorkflowStep]
    permissions: dict[str, str]


class _Workflow(TypedDict):
    jobs: dict[str, _WorkflowJob]


def development_workflow() -> _Workflow:
    return yaml.load(DEV_WORKFLOW.read_text(), Loader=yaml.BaseLoader)  # noqa: S506 -- BaseLoader is deliberate


def development_job_step(job_name: str, step_name: str) -> _WorkflowStep:
    steps = development_workflow()["jobs"][job_name]["steps"]
    for entry in steps:
        candidates = entry.get("parallel", [entry])
        for candidate in candidates:
            if candidate.get("name") == step_name:
                return candidate
    raise AssertionError(f"development workflow step not found: {step_name}")


def write_executable(path: Path, body: str) -> None:
    path.write_text(f"#!/usr/bin/env bash\nset -euo pipefail\n{body}\n")
    path.chmod(0o755)


def release_expressions() -> dict[str, str]:
    digest = f"sha256:{'a' * 64}"
    return {
        "${{ needs.release-metadata.outputs.version }}": "1.2.3",
        "${{ needs.release-metadata.outputs.image_version_tag }}": "v1.2.3",
        "${{ needs.release-metadata.outputs.api_image }}": "ghcr.io/example/api",
        "${{ needs.release-metadata.outputs.worker_image }}": "ghcr.io/example/worker",
        "${{ needs.publish-images.outputs.api_digest }}": digest,
        "${{ needs.publish-images.outputs.worker_digest }}": digest,
    }


def test_development_image_publication_records_only_the_verified_digest(
    tmp_path: Path,
) -> None:
    digest = f"sha256:{'a' * 64}"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    skopeo = fake_bin / "skopeo"
    skopeo.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$SKOPEO_LOG"
command=$1
shift
case "$command" in
  inspect)
    if [[ "${{@: -1}}" == *@sha256:* ]]; then
      printf '%s\\n' '{digest}'
      exit 0
    fi
    printf 'manifest unknown\\n' >&2
    exit 1
    ;;
  copy)
    digest_file=
    while (( $# )); do
      if [[ "$1" == --digestfile ]]; then
        digest_file=$2
        shift 2
      else
        shift
      fi
    done
    printf 'Copying 2 images generated from 2 images in list\\n'
    printf '%s\\n' '{digest}' > "$digest_file"
    ;;
  *)
    exit 64
    ;;
esac
"""
    )
    skopeo.chmod(0o755)
    output = tmp_path / "api.accepted-digest"
    skopeo_log = tmp_path / "skopeo.log"
    result = subprocess.run(
        [
            ROOT / "scripts/images/publish-immutable-image",
            "api",
            "ghcr.io/carstvaartjes/vonk-forge-api",
            digest,
            "dev-sha-" + "b" * 40,
            output,
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "SKOPEO_LOG": str(skopeo_log),
        },
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert output.read_text() == f"{digest}\n"
    assert "Copying 2 images generated from 2 images in list" in result.stderr
    assert result.stdout == ""
    assert (
        f"docker://ghcr.io/carstvaartjes/vonk-forge-api@{digest} "
        "docker://ghcr.io/carstvaartjes/vonk-forge-api:dev-sha-" + "b" * 40
    ) in skopeo_log.read_text()


def test_development_image_publication_reports_immutable_tag_digest_conflict(
    tmp_path: Path,
) -> None:
    expected = f"sha256:{'a' * 64}"
    observed = f"sha256:{'b' * 64}"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    skopeo = fake_bin / "skopeo"
    skopeo.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "${{@: -1}}" == *@sha256:* ]]; then
  printf '%s\\n' '{expected}'
else
  printf '%s\\n' '{observed}'
fi
"""
    )
    skopeo.chmod(0o755)

    result = subprocess.run(
        [
            ROOT / "scripts/images/publish-immutable-image",
            "api",
            "ghcr.io/carstvaartjes/vonk-forge-api",
            expected,
            "dev-sha-" + "c" * 40,
            tmp_path / "api.accepted-digest",
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
        },
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 1
    assert (
        "refusing to overwrite immutable api image tag: "
        f"existing={observed} expected={expected}"
    ) in result.stderr


def test_development_image_digest_collection_rejects_missing_parallel_output(
    tmp_path: Path,
) -> None:
    digest = f"sha256:{'a' * 64}"
    for identity in ("api", "worker"):
        (tmp_path / f"{identity}.accepted-digest").write_text(f"{digest}\n")
    output = tmp_path / "github-output"

    result = subprocess.run(
        [
            "bash",
            "-c",
            development_step_run("Collect immutable tested image digests"),
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "GITHUB_OUTPUT": str(output),
            "RUNNER_TEMP": str(tmp_path),
        },
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode != 0
    assert output.read_text().splitlines() == [
        f"api_digest={digest}",
        f"worker_digest={digest}",
    ]


def test_development_images_build_supported_linux_architectures_with_targeted_cache() -> (
    None
):
    text = DEV_WORKFLOW.read_text()
    workflow_data = yaml.safe_load(text)
    jobs = workflow_data["jobs"]
    publisher = text[text.index("  publish-development-images:") :]

    assert "build-oci-archives" not in jobs
    builds = [
        step
        for step in jobs["publish-development-images"]["steps"]
        if step.get("uses", "").startswith("docker/build-push-action@")
    ]
    assert builds
    for build in builds:
        assert re.search(_pinned("docker/build-push-action"), build["uses"])
        assert build["with"]["platforms"] == "linux/amd64,linux/arm64"
        assert build["with"]["sbom"] is True
        assert build["with"]["provenance"] == "mode=max"
    for role, image in (
        ("api", "${{ steps.metadata.outputs.api_image }}"),
        ("worker", "${{ steps.metadata.outputs.worker_image }}"),
        ("litellm", "ghcr.io/carstvaartjes/vonk-forge-litellm"),
    ):
        assert (
            f"type=oci,dest=${{{{ runner.temp }}}}/vonk-forge-{role}.oci.tar"
            in publisher
        )
        assert (
            f"type=image,name={image},push=true,push-by-digest=true,"
            "name-canonical=true,oci-mediatypes=true"
        ) in publisher
    # Separate role caches duplicate the shared graph export and compete with
    # test caches for the Actions quota. Both roles consume one registry cache;
    # only one exports all intermediate stages.
    controller_builds = [
        build["with"]
        for build in builds
        if build["with"].get("target") in {"api", "worker"}
    ]
    cache_sources = {build["cache-from"] for build in controller_builds}
    assert len(cache_sources) == 1
    assert next(iter(cache_sources)).startswith("type=registry,ref=")
    exporters = [
        build["cache-to"] for build in controller_builds if "cache-to" in build
    ]
    assert len(exporters) == 1
    assert exporters[0].replace(",mode=max", "") == next(iter(cache_sources))


def test_development_images_enable_arm64_emulation_before_building() -> None:
    text = DEV_WORKFLOW.read_text()
    publisher = text[text.index("  publish-development-images:") :]
    pinned_setup = re.search(_pinned("docker/setup-qemu-action"), publisher)
    assert pinned_setup is not None
    setup = pinned_setup.group(0)
    first_build = publisher.index("docker/build-push-action@")

    assert setup in publisher
    assert publisher.index(setup) < publisher.index("./.github/actions/setup-buildx")
    assert publisher.index(setup) < first_build
    qemu = publisher[publisher.index(setup) : first_build]
    assert (
        # The emulator stays digest-pinned, whether it is read from the CI
        # mirror or from upstream.
        "400a4873b838d1b89194d982c45e5fb3cda4593fbfd7e08a02e76b03b21166f0" in qemu
    )
    assert "platforms: arm64" in qemu
    assert "docker/build-push-action@" in publisher


def test_publisher_deep_scans_local_oci_content_without_uploading_archives() -> None:
    text = DEV_WORKFLOW.read_text()
    workflow_data = development_workflow()
    publisher = text[text.index("  publish-development-images:") :]
    scan = (ROOT / "scripts/images/accept-development-image-archive").read_text()

    jobs_with_package_write = [
        name
        for name, value in workflow_data["jobs"].items()
        if value.get("permissions", {}).get("packages") == "write"
    ]
    assert jobs_with_package_write == ["publish-development-images"]
    assert "scripts/images/accept-development-image-archive" in publisher
    for role in ("api", "worker", "litellm"):
        assert f"vonk-forge-{role}.oci.tar" in publisher
        assert f"development-role-receipt-{role}-${{{{ github.sha }}}}" in publisher
    assert "Upload exact OCI archive" not in text
    # Only the pull request's image references (digests) are downloaded;
    # archives come from this job's own builds, never transferred.
    steps = yaml.safe_load(text)["jobs"]["publish-development-images"]["steps"]
    downloads = [
        step["with"]
        for step in steps
        if "actions/download-artifact@" in step.get("uses", "")
    ]
    assert [download["pattern"] for download in downloads] == [
        "acceptance-image-*",
        "candidate-image-security-*",
    ]
    assert (
        ".oci.tar\n"
        not in publisher[publisher.index("uses: actions/upload-artifact@") :]
    )
    assert "publication-capsule" not in text
    assert "dev-image-publication-capsule" not in scan
    assert "dev-image-acceptance-receipt validate-archive" in scan
    receipt_tool = (ROOT / "scripts/images/dev-image-acceptance-receipt").read_text()
    assert "tarfile.open" in receipt_tool
    assert "member.isfile()" in receipt_tool
    assert "unsafe OCI archive member" in receipt_tool
    assert "sha256sum" in scan
    assert '"${descriptor_digest#sha256:}"' in scan
    assert '"${config_digest#sha256:}"' in scan
    assert '"${layer_digest#sha256:}"' in scan
    assert '"${statement_digest#sha256:}"' in scan
    assert ".architecture == $architecture" in scan
    assert '.rootfs.type == "layers"' in scan
    assert ".rootfs.diff_ids" in scan
    assert ".history[]" in scan
    assert "org.opencontainers.image.revision" in scan
    assert "scripts/images/verify-multiarch-image-manifest" in scan
    assert "https://spdx.dev/Document" in scan
    assert "https://slsa.dev/provenance/" in scan
    assert "docker://$image@$expected_digest" in scan
    assert '[[ "$remote_digest" != "$expected_digest" ]]' in scan
    assert '[[ "$local_digest" == "$expected_digest" ]]' not in scan
    assert 'cut -f 1,2 "$local_platform_records"' in scan
    assert 'cut -f 1,2 "$remote_platform_records"' in scan
    assert '"$scan_root/local-runnable-platforms.tsv"' in scan
    assert '"$scan_root/remote-runnable-platforms.tsv"' in scan
    assert "docker-daemon:" not in scan


def _write_receipt_fixture(root: Path) -> None:
    (root / "docker-compose.dev.yml").write_text("services: {}\n")
    (root / "docker-compose.pinned.yml").write_text("services: {}\n")


def _receipt_environment(tmp_path: Path) -> dict[str, str]:
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    write_executable(
        tools / "skopeo",
        """
if [[ "$1:$2" != "inspect:--raw" ]]; then
  exit 64
fi
printf '{"mediaType":"application/vnd.oci.image.index.v1+json"}'
""".strip(),
    )
    return {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"}


def _receipt_command(
    tmp_path: Path, mode: str, receipt: Path, publication_root: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            ROOT / "scripts/images/dev-image-acceptance-receipt",
            mode,
            receipt,
            "a" * 40,
            "12345",
            "2",
            publication_root,
        ],
        cwd=ROOT,
        env=_receipt_environment(tmp_path),
        capture_output=True,
        check=False,
        text=True,
    )


def _create_v3_receipt(tmp_path: Path) -> tuple[Path, Path, str]:
    publication_root = tmp_path / "accepted"
    publication_root.mkdir()
    _write_receipt_fixture(publication_root)
    role_root = tmp_path / "roles"
    role_root.mkdir()
    environment = _receipt_environment(tmp_path)
    tool = ROOT / "scripts/images/dev-image-acceptance-receipt"
    commit = "a" * 40
    run_id = "12345"
    run_attempt = "2"
    manifest = b'{"mediaType":"application/vnd.oci.image.index.v1+json"}'
    expected_digest = f"sha256:{hashlib.sha256(manifest).hexdigest()}"
    for role in ("api", "worker", "litellm"):
        image = f"ghcr.io/carstvaartjes/vonk-forge-{role}"
        result = subprocess.run(
            [
                tool,
                "create-role",
                role_root / f"{role}.role-receipt.json",
                commit,
                run_id,
                run_attempt,
                role,
                image,
                expected_digest,
            ],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            check=False,
            text=True,
        )
        assert result.returncode == 0, result.stderr

    collected = subprocess.run(
        [tool, "collect", role_root, commit, run_id, run_attempt],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
    )
    receipt = publication_root / "acceptance-receipt.json"
    aggregated = subprocess.run(
        [
            tool,
            "aggregate",
            receipt,
            commit,
            run_id,
            run_attempt,
            role_root,
            publication_root,
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
    )
    verified = _receipt_command(tmp_path, "verify", receipt, publication_root)

    assert collected.returncode == 0, collected.stderr
    assert collected.stdout.splitlines() == [
        f"api_digest={expected_digest}",
        f"worker_digest={expected_digest}",
        f"litellm_digest={expected_digest}",
    ]
    assert aggregated.returncode == 0, aggregated.stderr
    assert verified.returncode == 0, verified.stderr
    return publication_root, receipt, expected_digest


def test_role_receipts_aggregate_without_retransferring_archives(
    tmp_path: Path,
) -> None:
    publication_root, receipt, expected_digest = _create_v3_receipt(tmp_path)
    document = json.loads(receipt.read_text())

    assert document["schema"] == "vonk-forge.dev-image-acceptance.v3"
    assert document["run_attempt"] == "2"
    assert set(document["roles"]) == {"api", "worker", "litellm"}
    for role in ("api", "worker", "litellm"):
        image = f"ghcr.io/carstvaartjes/vonk-forge-{role}"
        assert document["roles"][role] == {
            "artifact": (f"development-role-receipt-{role}-{'a' * 40}-12345-2"),
            "image": image,
            "manifest_digest": expected_digest,
            "source": f"{image}@{expected_digest}",
        }
    assert not list(publication_root.glob("*.oci.tar"))


def test_development_image_archive_validation_rejects_links(tmp_path: Path) -> None:
    archive = tmp_path / "unsafe.oci.tar"
    with tarfile.open(archive, "w") as stream:
        for name, body in (
            ("index.json", b"{}"),
            ("oci-layout", b'{"imageLayoutVersion":"1.0.0"}'),
        ):
            member = tarfile.TarInfo(name)
            member.size = len(body)
            stream.addfile(member, io.BytesIO(body))
        link = tarfile.TarInfo("blobs")
        link.type = tarfile.SYMTYPE
        link.linkname = "../../outside"
        stream.addfile(link)

    result = subprocess.run(
        [
            ROOT / "scripts/images/dev-image-acceptance-receipt",
            "validate-archive",
            archive,
        ],
        cwd=ROOT,
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode != 0
    assert "OCI archive directory member is invalid" in result.stderr


def test_development_image_receipt_binds_registry_sources_and_compose(
    tmp_path: Path,
) -> None:
    _, receipt, expected_digest = _create_v3_receipt(tmp_path)
    document = json.loads(receipt.read_text())
    api = document["roles"]["api"]

    assert document["schema"] == "vonk-forge.dev-image-acceptance.v3"
    assert document["run_attempt"] == "2"
    assert api["image"] == "ghcr.io/carstvaartjes/vonk-forge-api"
    assert api["manifest_digest"] == expected_digest
    assert api["source"] == f"{api['image']}@{expected_digest}"
    assert "archive" not in api
    assert "publication_capsule" not in api
    assert set(document["compose"]) == {
        "docker-compose.dev.yml",
        "docker-compose.pinned.yml",
    }


@pytest.mark.parametrize(
    "mutation",
    ["wrong_repository", "swapped_role", "wrong_digest", "missing_role", "extra_field"],
)
def test_development_image_receipt_rejects_invalid_registry_identity(
    tmp_path: Path, mutation: str
) -> None:
    publication_root, receipt, _ = _create_v3_receipt(tmp_path)
    document = json.loads(receipt.read_text())
    api = document["roles"]["api"]
    if mutation == "wrong_repository":
        api["image"] = "ghcr.io/carstvaartjes/not-vonk-forge-api"
    elif mutation == "swapped_role":
        api["image"] = "ghcr.io/carstvaartjes/vonk-forge-worker"
    elif mutation == "wrong_digest":
        api["manifest_digest"] = f"sha256:{'f' * 64}"
    elif mutation == "missing_role":
        del document["roles"]["litellm"]
    else:
        api["unexpected"] = True
    receipt.write_text(json.dumps(document))

    verified = _receipt_command(tmp_path, "verify", receipt, publication_root)

    assert verified.returncode != 0


def test_development_image_receipt_rejects_wrong_run_attempt(tmp_path: Path) -> None:
    publication_root, receipt, _ = _create_v3_receipt(tmp_path)
    result = subprocess.run(
        [
            ROOT / "scripts/images/dev-image-acceptance-receipt",
            "verify",
            receipt,
            "a" * 40,
            "12345",
            "3",
            publication_root,
        ],
        cwd=ROOT,
        env=_receipt_environment(tmp_path),
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode != 0


def test_development_image_receipt_rejects_duplicate_json_keys(tmp_path: Path) -> None:
    publication_root, receipt, _ = _create_v3_receipt(tmp_path)
    original = receipt.read_text()
    receipt.write_text(
        '{\n  "schema": "vonk-forge.dev-image-acceptance.v3",\n' + original.lstrip()[1:]
    )

    verified = _receipt_command(tmp_path, "verify", receipt, publication_root)

    assert verified.returncode != 0
    assert "duplicate keys" in verified.stderr


def test_development_image_receipt_rejects_changed_compose(tmp_path: Path) -> None:
    publication_root, receipt, _ = _create_v3_receipt(tmp_path)
    (publication_root / "docker-compose.dev.yml").write_text("services: {bad: {}}\n")

    verified = _receipt_command(tmp_path, "verify", receipt, publication_root)

    assert verified.returncode != 0
    assert "accepted docker-compose.dev.yml does not match its receipt" in (
        verified.stderr
    )


def image_descriptor(architecture: str, marker: str) -> dict[str, object]:
    return {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "digest": f"sha256:{marker * 64}",
        "platform": {"os": "linux", "architecture": architecture},
    }


def attestation_descriptor(subject_marker: str, marker: str) -> dict[str, object]:
    return {
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "digest": f"sha256:{marker * 64}",
        "platform": {"os": "unknown", "architecture": "unknown"},
        "annotations": {
            "vnd.docker.reference.type": "attestation-manifest",
            "vnd.docker.reference.digest": f"sha256:{subject_marker * 64}",
        },
    }


def verify_multiarch_fixture(tmp_path: Path, manifests: list[dict[str, object]]):
    fixture = tmp_path / "manifest.json"
    fixture.write_text(
        json.dumps(
            {
                "mediaType": "application/vnd.oci.image.index.v1+json",
                "manifests": manifests,
            }
        )
    )
    return subprocess.run(
        [ROOT / "scripts/images/verify-multiarch-image-manifest", fixture],
        capture_output=True,
        check=False,
        text=True,
    )


def test_multiarch_manifest_contract_binds_attestations_to_each_leaf(
    tmp_path: Path,
) -> None:
    result = verify_multiarch_fixture(
        tmp_path,
        [
            image_descriptor("amd64", "a"),
            image_descriptor("arm64", "b"),
            attestation_descriptor("a", "c"),
            attestation_descriptor("b", "d"),
        ],
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"amd64\tsha256:{'a' * 64}\tsha256:{'c' * 64}",
        f"arm64\tsha256:{'b' * 64}\tsha256:{'d' * 64}",
    ]


@pytest.mark.parametrize(
    "invalid_descriptor",
    [
        image_descriptor("s390x", "e"),
        image_descriptor("amd64", "e"),
        attestation_descriptor("e", "f"),
    ],
)
def test_multiarch_manifest_contract_rejects_extra_or_unbound_descriptors(
    tmp_path: Path, invalid_descriptor: dict[str, object]
) -> None:
    result = verify_multiarch_fixture(
        tmp_path,
        [
            image_descriptor("amd64", "a"),
            image_descriptor("arm64", "b"),
            attestation_descriptor("a", "c"),
            attestation_descriptor("b", "d"),
            invalid_descriptor,
        ],
    )

    assert result.returncode != 0


def rendered_step_run(job_name: str, step_name: str) -> str:
    script = step_run(job_name, step_name)
    for expression, value in release_expressions().items():
        script = script.replace(expression, value)
    validator = ROOT / "scripts/images/validate-container-release-digests"
    return script.replace(
        "scripts/images/validate-container-release-digests", str(validator)
    )


def test_release_metadata_is_tag_only_and_read_only() -> None:
    # The caller owns the condition; the called workflow has none of its own.
    call = job("stable-release", CI_WORKFLOW)
    assert "github.ref_type == 'tag'" in call
    assert "startsWith(github.ref_name, 'v')" in call
    assert "vars.VONK_PLATFORM_RELEASES_ENABLED == 'true'" in call
    assert "vars.VONK_CONTAINER_RELEASES_ENABLED == 'true'" in call
    assert "needs: [ci-gate]" in call
    assert "scripts/images/container-release-metadata" in workflow()
    metadata = job("release-metadata")
    for output in (
        "image_version_tag",
        "dev_tag",
        "latest_alias",
        "api_dev_source",
        "worker_dev_source",
    ):
        assert f"{output}: ${{{{ steps.release.outputs.{output} }}}}" in metadata


def test_release_tag_is_ssh_signed_trusted_and_reachable_from_main() -> None:
    metadata = job("release-metadata")
    verify = workflow_step("release-metadata", "Verify signed accepted release tag")

    assert "fetch-depth: 0" in workflow_step(
        "release-metadata", "Check out tagged commit"
    )
    assert "+refs/heads/main:refs/remotes/origin/main" in verify
    assert "git show refs/remotes/origin/main:.github/release-allowed-signers" in verify
    assert "git cat-file -t" in verify
    assert "= tag" in verify
    assert "gpg.format=ssh" in verify
    assert "gpg.ssh.allowedSignersFile" in verify
    assert "verify-tag" in verify
    assert "git merge-base --is-ancestor" in verify
    assert metadata.index("Verify signed accepted release tag") < metadata.index(
        "Validate release metadata"
    )
    assert "tag_oid: ${{ steps.authority.outputs.tag_oid }}" in metadata
    assert "printf 'tag_oid=%s\\n'" in verify


def test_immutable_tag_authority_is_threaded_into_reusable_publishers() -> None:
    metadata = job("release-metadata")
    package = job("build-agent-package")
    apt = job("publish-apt")

    assert "tag_oid: ${{ steps.authority.outputs.tag_oid }}" in metadata
    for caller in (package, apt):
        assert "source_sha: ${{ github.sha }}" in caller
        assert "tag_name: ${{ github.ref_name }}" in caller
        assert "tag_oid: ${{ needs.release-metadata.outputs.tag_oid }}" in caller


def test_each_protected_production_mutation_revalidates_exact_tag_authority() -> None:
    boundaries = {
        "publish-images": (
            "Log in to GHCR",
            "Promote accepted API image",
            "Promote accepted worker image",
            "Promote accepted LiteLLM image",
        ),
        "release-manifest": ("Create public GitHub Release",),
    }
    for job_name, mutations in boundaries.items():
        job_text = job(job_name)
        for mutation in mutations:
            mutation_index = job_text.index(f"- name: {mutation}")
            prior = job_text[:mutation_index]
            authority_index = prior.rfind(
                "scripts/release/verify-release-tag-authority"
            )
            assert authority_index >= 0, f"{job_name}: {mutation} lacks revalidation"
            authority_step_start = prior.rfind("- name:", 0, authority_index)
            authority_step = prior[authority_step_start:]
            assert "needs.release-metadata.outputs.tag_oid" in authority_step
            assert "github.sha" in authority_step


def test_alias_reconciliation_binds_selected_release_to_signed_tag_revision() -> None:
    alias = installer_job("promote")
    evidence = installer_step(
        "promote", "Promote accepted images and advance installer pointer last"
    )

    assert "actions: read" in alias
    assert "packages: write" in alias
    assert "SOURCE_SHA" in alias
    assert "AUTHORITY_REF" in alias
    assert "TAG_OID" in alias
    assert "scripts/images/promote-accepted-channel" in evidence
    assert evidence.index("scripts/images/promote-accepted-channel") < evidence.index(
        "| tee"
    )
    assert '"$CHANNEL" "$AUTHORITY_REF" "$SOURCE_SHA" "$TAG_OID"' in evidence
    assert "installer-publication" in evidence
    assert "promotion-receipt.jsonl" in evidence


def test_production_release_retries_reconcile_immutable_outputs_before_completion() -> (
    None
):
    release = workflow_step("release-manifest", "Create public GitHub Release")
    aliases = installer_step(
        "promote", "Promote accepted images and advance installer pointer last"
    )

    assert "scripts/release/reconcile-github-release" in release
    assert "SOURCE_SHA: ${{ github.sha }}" in release
    assert "scripts/images/promote-accepted-channel" in aliases
    assert "advance installer pointer last" in aliases.lower()


def test_alias_uses_only_attested_immutable_release_assets_before_parsing() -> None:
    promote = installer_job("promote")
    evidence = installer_step(
        "promote", "Promote accepted images and advance installer pointer last"
    )
    assert "Download immutable candidate publication bundle" in promote
    assert "Download signed acceptance receipt" in promote
    assert "VONK_INSTALLER_ACCEPTANCE_KEY_FINGERPRINT" in evidence
    assert "SOURCE_SHA" in evidence
    assert "TAG_OID" in evidence
    assert "r2:$R2_INSTALLER_PUBLIC_BUCKET" in evidence
    assert "installer-publication/installer-publication" in evidence

    validated = job("validate-release-images")
    assert "attestations: read" in validated
    for role, variable in (
        ("API", "API"),
        ("worker", "WORKER"),
        ("LiteLLM", "LITELLM"),
    ):
        evidence = workflow_step(
            "validate-release-images", f"Validate accepted {role} image"
        )
        assert f'gh attestation verify "oci://${variable}_IMAGE@$digest"' in evidence
        assert (
            '--signer-workflow "$GITHUB_REPOSITORY/.github/workflows/dev-images.yml"'
            in evidence
        )
        assert '--signer-digest "$GITHUB_SHA"' in evidence
        assert '--source-digest "$GITHUB_SHA"' in evidence
        assert "--source-ref refs/heads/main" in evidence
        assert "--deny-self-hosted-runners" in evidence
    assert "needs: [validate-release-images, release-metadata]" in job("publish-images")


def test_release_signer_allowlist_contains_only_public_ssh_authority() -> None:
    text = ALLOWED_SIGNERS.read_text(encoding="utf-8")

    assert text.endswith("\n")
    assert "\n" in text
    assert "\n" not in text.partition("\n")[2]
    assert "release@vonkforge.ai ssh-ed25519 " in text
    assert "PRIVATE" not in text


def test_production_compose_binds_actual_digest_pinned_build_outputs() -> None:
    builder = job("publish-images")
    build = workflow_step("publish-images", "Render canonical production Compose")

    assert "scripts/release/render-production-compose" in build
    assert "steps.api.outputs.digest" in build
    assert "steps.worker.outputs.digest" in build
    assert "docker-compose.production.yml" in build
    assert "control-deployment" not in builder
    assert "platform-release.json" not in builder


def test_release_attaches_canonical_production_compose() -> None:
    manifest = job("release-manifest")
    assert "Download platform publication evidence" in manifest
    release = workflow_step("release-manifest", "Create public GitHub Release")
    assert "docker-compose.production.yml" in release
    for obsolete in (
        "control-deployment-descriptor.json",
        "bundle-publication.json",
        "platform-release.json",
    ):
        assert obsolete not in release


def test_release_chain_is_default_off_and_dependency_gated() -> None:
    call = job("stable-release", CI_WORKFLOW)
    publisher = job("publish-images")

    assert "vars.VONK_CONTAINER_RELEASES_ENABLED == 'true'" in call
    assert "needs: [validate-release-images, release-metadata]" in publisher


def test_tag_release_builds_agent_package_from_same_release_metadata() -> None:
    package = job("build-agent-package")
    manifest = job("release-manifest")
    metadata = workflow_step("release-metadata", "Validate release metadata")

    assert "needs: [release-metadata]" in package
    assert "uses: ./.github/actions/agent-package-build" in package
    assert "scripts/agent/agent-package-metadata" in metadata
    assert 'production "$GITHUB_REF_TYPE" "$GITHUB_REF_NAME"' in metadata
    assert '"$GITHUB_SHA" 0' in metadata
    assert re.search(r"git show(?: -s)? --format=%ct", metadata) is None
    assert "channel: stable" in package
    assert "publication_sequence: '0'" in package
    for input_name in (
        "version",
        "next_version",
        "arm64_package",
        "artifact_name",
    ):
        assert (
            f"{input_name}: ${{{{ needs.release-metadata.outputs.{input_name} }}}}"
            in package
        )
    assert "environment: agent-release" in package
    assert "artifact-metadata: write" in package
    assert "attestations: write" in package
    assert "id-token: write" in package
    assert (
        "release_private_key: ${{ secrets.VONK_AGENT_RELEASE_PRIVATE_KEY }}" in package
    )
    assert "secrets:" not in package
    for forbidden in (
        "scripts/agent/build-agent-deb",
        "dpkg -i",
        "cosign sign-blob",
    ):
        assert forbidden not in package
    assert "build-agent-package" in manifest.split("needs:", 1)[1].splitlines()[0]
    assert "release-output/agent-package/$ARM64_PACKAGE" in manifest
    assert "release-output/agent-package/$AMD64_PACKAGE" not in manifest


def test_public_release_has_no_amd64_spark_package_lifecycle() -> None:
    text = workflow()

    assert "native-amd64-agent-lifecycle" not in text
    assert "amd64_package" not in job("build-agent-package")


def test_tag_release_attaches_agent_package_to_public_release() -> None:
    release = workflow_step("release-manifest", "Create public GitHub Release")

    assert (
        "ARM64_PACKAGE: ${{ needs.build-agent-package.outputs.arm64_package }}"
        in release
    )
    assert "VERSION: ${{ needs.build-agent-package.outputs.version }}" in release
    for asset in (
        '"release-output/agent-package/$ARM64_PACKAGE"',
        '"release-output/agent-package/${package}.host.sig"',
        '"release-output/agent-package/vonk-forge-systemd-security.json"',
    ):
        assert asset in release
    assert "scripts/release/reconcile-github-release" in release


def test_apt_publication_consumes_the_unified_release_artifact() -> None:
    apt = job("publish-apt")

    assert "needs: [release-metadata, build-agent-package, release-manifest]" in apt
    assert "if: needs.release-manifest.result == 'success'" in apt
    # Nothing reads apt; its failure must not fail ci and skip promotion.
    assert "continue-on-error: true" in apt
    assert "if: failure()" in apt
    assert "uses: ./.github/actions/agent-apt-publish" in apt
    assert "channel: stable" in apt
    assert "version: ${{ needs.build-agent-package.outputs.version }}" in apt
    assert (
        "arm64_package: ${{ needs.build-agent-package.outputs.arm64_package }}" in apt
    )
    assert "amd64_package" not in apt
    assert (
        "artifact_name: ${{ needs.build-agent-package.outputs.artifact_name }}" in apt
    )
    assert "environment: apt-release" in apt
    assert "source_sha: ${{ github.sha }}" in apt
    assert "permissions:\n      contents: read" in apt
    assert "contents: write" not in apt
    assert "id-token: write" not in apt
    assert "secrets:" not in apt
    for required in (
        "r2_apt_public_bucket: ${{ vars.R2_APT_PUBLIC_BUCKET }}",
        "r2_apt_state_bucket: ${{ vars.R2_APT_STATE_BUCKET }}",
        "apt_repository_gpg_private_key: ${{ secrets.APT_REPOSITORY_GPG_PRIVATE_KEY }}",
    ):
        assert required in apt
    for forbidden in (
        "scripts/agent/verify-agent-deb",
        "aptly ",
        "rclone ",
    ):
        assert forbidden not in apt
    assert "dev:apt-development" in APT_WORKFLOW.read_text()
    assert "stable:apt-release" in APT_WORKFLOW.read_text()


def test_manual_agent_validation_does_not_publish_a_second_tag_release() -> None:
    agent_workflow = (ROOT / ".github/workflows/agent-release.yml").read_text()
    assert 'push:\n    tags: ["v*"]' not in agent_workflow


def test_release_builds_are_per_version_and_alias_jobs_reconcile_globally() -> None:
    text = workflow()
    publisher = job("publish-images")

    assert "group: vonk-forge-container-publication-${{" in publisher
    assert "needs.release-metadata.outputs.version" in publisher
    assert "cancel-in-progress: false" in publisher
    assert publisher.index("concurrency:") < publisher.index(
        "Promote accepted API image"
    )
    assert "group: vonk-forge-container-publication-" in text
    assert (
        "group: vonk-forge-container-publication-"
        not in text.partition("group: vonk-forge-container-publication-")[2]
    )


def test_publisher_uses_pinned_docker_actions_and_exact_artifacts() -> None:
    text = workflow() + CI_WORKFLOW.read_text()
    publisher = job("publish-images")
    for action in (
        "docker/login-action",
        "docker/build-push-action",
    ):
        assert re.search(_pinned(action), text), action
    assert "docker/build-push-action@" not in publisher
    metadata = (ROOT / "scripts/images/container-release-metadata").read_text()
    for package in (
        "vonk-forge-api",
        "vonk-forge-worker",
        "vonk-forge-litellm",
    ):
        assert package in metadata


def test_complete_summary_uses_all_three_build_digests() -> None:
    summary = workflow_step("publish-images", "Write digest-pinned image summary")
    run = step_run("publish-images", "Write digest-pinned image summary")
    for variable in (
        "CONTROL_API_IMAGE",
        "CONTROL_WORKER_IMAGE",
        "LITELLM_IMAGE",
    ):
        assert variable in run
    for digest in (
        "steps.api.outputs.digest",
        "steps.worker.outputs.digest",
        "steps.litellm.outputs.digest",
    ):
        assert digest in run
    assert "$GITHUB_STEP_SUMMARY" in run
    assert "```dotenv" in summary


def test_public_input_scanner_runs_before_every_image_build() -> None:
    validator = job("validate-release-images")
    publisher = job("publish-images")
    assert "scripts/images/verify-public-image-inputs" in validator
    assert "scripts/release/verify-supply-chain --output-dir" in validator
    assert "scripts/images/verify-public-image-inputs" not in publisher
    assert "scripts/release/verify-supply-chain" not in publisher


def test_supply_chain_evidence_gate_runs_on_every_full_run() -> None:
    """A stale manifest must fail a pull request, not only a release tag.

    ``validate-release-images`` needs release metadata and image attestations,
    so it only runs once a tag is already being published.  The offline
    supply-chain verifier also runs in the ``contract-checks`` job (every full run), which
    is what makes an invalidated SBOM, protocol wheel or image pin fail before
    publication; that job must stay independent of the release metadata chain.
    """

    gate = job("contract-checks", CI_WORKFLOW)
    assert "release-metadata" not in gate
    assert "scripts/build-control-wheel" in gate
    assert (
        'scripts/release/verify-supply-chain --output-dir "$RUNNER_TEMP/supply-chain" --json'
        in gate
    )


def test_api_worker_and_litellm_are_promoted_from_accepted_dev_manifests() -> None:
    publisher = job("publish-images")
    assert "Build and push API image" not in publisher
    assert "Build and push worker image" not in publisher
    assert "docker/build-push-action@" not in publisher

    for role in ("API", "worker", "LiteLLM"):
        validation = workflow_step(
            "validate-release-images", f"Validate accepted {role} image"
        )
        promotion = workflow_step("publish-images", f"Promote accepted {role} image")
        assert "dev_source" in validation.lower()
        assert "skopeo inspect --format '{{.Digest}}'" in validation
        assert "gh attestation verify" in validation
        assert "--signer-workflow" in validation
        assert '--source-digest "$GITHUB_SHA"' in validation
        assert "--source-ref refs/heads/main" in validation
        assert "refusing to overwrite immutable" in validation
        assert "manifest unknown|name unknown|not found" in validation
        assert "GITHUB_OUTPUT" in validation
        assert "docker buildx imagetools create" in promotion
        assert "refusing to overwrite immutable" in promotion
        assert "manifest unknown|name unknown|not found" in promotion
        assert "needs.validate-release-images.outputs" in promotion
        assert "IMAGE_VERSION_TAG" in promotion
        assert "GITHUB_OUTPUT" in promotion
        assert ":latest" not in promotion
        assert ":dev" not in promotion


def test_latest_alias_advances_only_after_release_evidence() -> None:
    promotion = (ROOT / "scripts/images/promote-accepted-channel").read_text()
    postconditions = (
        ROOT / "scripts/images/verify-production-alias-postconditions"
    ).read_text()
    gate = installer_job("promote")
    assert "needs: [authority, release-acceptance, producers]" in gate
    assert "needs.authority.result == 'success'" in gate
    assert "needs['release-acceptance'].result == 'success'" in gate
    assert '"${publication[@]}" --preflight-only' in promotion
    assert promotion.index('"${publication[@]}" --preflight-only') < promotion.index(
        "scripts/images/promote-image-aliases"
    )
    assert ".channel == $channel and .source_sha == $source" in promotion
    assert "alias=latest" in promotion
    assert "alias=dev" in promotion
    assert '--commit "$0" commit "$@"' in promotion
    commit = promotion[
        promotion.index("if [[ $mode == commit ]]") : promotion.index(
            "# Validate signed acceptance"
        )
    ]
    assert commit.index("verify_authority") < commit.index('"${publication[@]}"')
    assert "scripts/images/verify-production-alias-postconditions" in promotion
    assert "scripts/release/verify-release-tag-authority" in postconditions
    assert "(.immutable == true)" in postconditions
    assert 'test "${observed_tags[0]:-}" = "$target_tag"' in postconditions


def test_accepted_installer_promotion_binds_authority_and_pointer_last() -> None:
    promotion = installer_job("promote")
    evidence = installer_step(
        "promote", "Promote accepted images and advance installer pointer last"
    )
    assert "needs: [authority, release-acceptance, producers]" in installer_workflow()
    assert "environment: installer-promotion-" in promotion
    assert "cancel-in-progress: false" in promotion
    assert "scripts/images/promote-accepted-channel" in evidence
    assert '"$CHANNEL" "$AUTHORITY_REF" "$SOURCE_SHA" "$TAG_OID"' in evidence
    assert "r2:$R2_INSTALLER_PUBLIC_BUCKET" in evidence
    assert "promotion-receipt.jsonl" in evidence
    assert "GITHUB_TOKEN: ${{ github.token }}" in evidence
    assert "advance installer pointer last" in evidence.lower()


def test_manifest_receives_digests_only_through_environment() -> None:
    step = workflow_step("release-manifest", "Create digest-pinned image environment")
    run = step_run("release-manifest", "Create digest-pinned image environment")

    for name, output in (
        ("CONTROL_API_DIGEST", "api_digest"),
        ("CONTROL_WORKER_DIGEST", "worker_digest"),
        ("LITELLM_DIGEST", "litellm_digest"),
    ):
        assert f"{name}: ${{{{ needs.publish-images.outputs.{output} }}}}" in step
        assert f"needs.publish-images.outputs.{output}" not in run
    assert (
        "CONTROL_API_IMAGE: ${{ needs.release-metadata.outputs.api_image }}:"
        "${{ needs.release-metadata.outputs.image_version_tag }}"
    ) in step
    assert (
        "CONTROL_WORKER_IMAGE: ${{ needs.release-metadata.outputs.worker_image }}:"
        "${{ needs.release-metadata.outputs.image_version_tag }}"
    ) in step


def test_release_manifest_checks_out_scripts_before_using_them() -> None:
    manifest = job("release-manifest")
    checkout = workflow_step("release-manifest", "Check out tagged commit")

    assert "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1" in checkout
    assert "persist-credentials: false" in checkout
    assert manifest.index("Check out tagged commit") < manifest.index(
        "scripts/images/validate-container-release-digests"
    )


def test_manifest_rejects_invalid_digests_before_creating_assets(
    tmp_path: Path,
) -> None:
    script = rendered_step_run(
        "release-manifest", "Create digest-pinned image environment"
    )
    valid = f"sha256:{'a' * 64}"
    invalid_sets = (
        ("", valid, valid),
        (valid, "sha256:abc", valid),
        (valid, valid, f"sha256:{'A' * 64}"),
    )

    for index, digests in enumerate(invalid_sets):
        target = tmp_path / str(index)
        target.mkdir()
        result = subprocess.run(
            ["bash", "-c", f"set -euo pipefail\n{script}"],
            cwd=target,
            env={
                **os.environ,
                "CONTROL_API_IMAGE": "ghcr.io/example/api:1.2.3",
                "CONTROL_WORKER_IMAGE": "ghcr.io/example/worker:1.2.3",
                "LITELLM_IMAGE": "ghcr.io/example/litellm:1.2.3",
                "CONTROL_API_DIGEST": digests[0],
                "CONTROL_WORKER_DIGEST": digests[1],
                "LITELLM_DIGEST": digests[2],
            },
            check=False,
            capture_output=True,
            text=True,
        )

        assert result.returncode != 0
        assert not (target / "vonk-forge-images.env").exists()
        assert not (target / "vonk-forge-images.env.sha256").exists()


def test_manifest_accepts_valid_digests_and_checksums_the_asset(
    tmp_path: Path,
) -> None:
    script = rendered_step_run(
        "release-manifest", "Create digest-pinned image environment"
    )
    digest = f"sha256:{'a' * 64}"
    result = subprocess.run(
        ["bash", "-c", f"set -euo pipefail\n{script}"],
        cwd=tmp_path,
        env={
            **os.environ,
            "CONTROL_API_IMAGE": "ghcr.io/example/api:1.2.3",
            "CONTROL_WORKER_IMAGE": "ghcr.io/example/worker:1.2.3",
            "LITELLM_IMAGE": "ghcr.io/example/litellm:1.2.3",
            "CONTROL_API_DIGEST": digest,
            "CONTROL_WORKER_DIGEST": digest,
            "LITELLM_DIGEST": digest,
        },
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "vonk-forge-images.env").read_text() == (
        f"CONTROL_API_IMAGE=ghcr.io/example/api:1.2.3@{digest}\n"
        f"CONTROL_WORKER_IMAGE=ghcr.io/example/worker:1.2.3@{digest}\n"
        f"LITELLM_IMAGE=ghcr.io/example/litellm:1.2.3@{digest}\n"
    )
    checksum = subprocess.run(
        ["sha256sum", "--check", "vonk-forge-images.env.sha256"],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert checksum.returncode == 0, checksum.stderr


def test_final_job_creates_checksum_protected_public_release_asset() -> None:
    text = workflow()
    assert "release-manifest:" in text
    assert "vonk-forge-images.env" in text
    assert "sha256sum" in text
    assert "scripts/release/reconcile-github-release" in text
    assert "GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}" in text


_FAKE_GIT_SCRIPT = """#!/usr/bin/env python3
import hashlib, json, os, pathlib, sys

state_dir = pathlib.Path(__file__).resolve().parents[1]
state = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
blobs = state_dir / "blobs"
blobs.mkdir(exist_ok=True)
args = sys.argv[1:]

def resolve_snapshot(ref: str) -> pathlib.Path:
    commit = state["trees"].get(ref, ref)
    return state_dir / "snapshots" / commit

if args[:1] == ["rev-parse"]:
    target = args[-1]
    if target.endswith("^{tree}"):
        commit = target[:-7]
        if commit not in state["commits"]:
            sys.exit(1)
        print(state["commits"][commit]["tree"])
        sys.exit(0)
    if target == "HEAD":
        print(state["head"])
        sys.exit(0)
    sys.exit(1)

if args[:2] == ["merge-base", "--is-ancestor"]:
    built, accepted = args[2], args[3]
    cur = accepted
    while cur is not None:
        if cur == built:
            sys.exit(0)
        cur = state["commits"].get(cur, {}).get("parent")
    sys.exit(1)

if args[:2] == ["cat-file", "-e"]:
    ref, rel = args[2].split(":", 1)
    p = resolve_snapshot(ref) / rel
    sys.exit(0 if (p.exists() or p.is_symlink()) else 1)

if args[:2] == ["cat-file", "blob"]:
    sys.stdout.buffer.write((blobs / args[2]).read_bytes())
    sys.exit(0)

if args[:3] == ["ls-tree", "-r", "-z"]:
    ref = args[3]
    paths = args[5:] if len(args) > 5 and args[4] == "--" else []
    snap = resolve_snapshot(ref)
    out = bytearray()
    seen = set()
    for rel in sorted(paths):
        target = snap / rel
        items = sorted(target.rglob("*")) if (target.is_dir() and not target.is_symlink()) else [target]
        for item in items:
            if not (item.exists() or item.is_symlink()):
                continue
            if item.is_dir() and not item.is_symlink():
                continue
            key = item.relative_to(snap).as_posix()
            if key in seen:
                continue
            seen.add(key)
            if item.is_symlink():
                mode = "120000"
                data = item.readlink().as_posix().encode("utf-8")
            else:
                mode = "100755" if (item.stat().st_mode & 0o111) else "100644"
                data = item.read_bytes()
            sha = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\\0" + data).hexdigest()
            (blobs / sha).write_bytes(data)
            out.extend(f"{mode} blob {sha}\\t{key}\\0".encode("utf-8"))
    sys.stdout.buffer.write(out)
    sys.exit(0)

sys.exit(2)
"""


def _fake_git_env(repo: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    fake_bin = repo.parent / "fake-git/bin"
    env = {**os.environ, **(extra or {})}
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    return env


def _image_tree(repo: Path, commit: str) -> str:
    state = json.loads(
        (repo.parent / "fake-git/state.json").read_text(encoding="utf-8")
    )
    return str(state["commits"][commit]["tree"])


@pytest.fixture
def reusable_image_repo(tmp_path):
    policy = runpy.run_path(str(ROOT / "scripts/images/dev-image-inputs"))
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in (
        *policy["POLICY"],
        *(p for paths in policy["CONTEXTS"].values() for p in paths),
    ):
        source = ROOT / name
        destination = repo / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True)
        else:
            shutil.copy2(source, destination)
    state_dir = tmp_path / "fake-git"
    (state_dir / "bin").mkdir(parents=True)
    (state_dir / "snapshots").mkdir(parents=True)
    (state_dir / "state.json").write_text(
        json.dumps({"head": None, "commits": {}, "trees": {}}), encoding="utf-8"
    )
    fake_git = state_dir / "bin/git"
    fake_git.write_text(_FAKE_GIT_SCRIPT, encoding="utf-8")
    fake_git.chmod(0o755)
    return repo


def _image_commit(repo: Path, *, parent: str | None = None) -> str:
    state_dir = repo.parent / "fake-git"
    state_path = state_dir / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    actual_parent = state["head"] if parent is None else parent
    digest = hashlib.sha256()
    for path in sorted(repo.rglob("*")):
        relative = path.relative_to(repo).as_posix()
        if path.is_symlink():
            data = b"L" + path.readlink().as_posix().encode("utf-8")
        elif path.is_dir():
            continue
        else:
            mode = path.stat().st_mode & 0o777
            data = f"F{mode:o}".encode() + path.read_bytes()
        digest.update(relative.encode("utf-8") + b"\0" + data + b"\0")
    tree = digest.hexdigest()[:40]
    commit = hashlib.sha256(
        f"{actual_parent or ''}:{tree}:{len(state['commits'])}".encode()
    ).hexdigest()[:40]
    snapshot = state_dir / "snapshots" / commit
    shutil.copytree(repo, snapshot, symlinks=True)
    state["commits"][commit] = {"tree": tree, "parent": actual_parent}
    state["trees"][tree] = commit
    state["head"] = commit
    state_path.write_text(json.dumps(state), encoding="utf-8")
    return commit


def _image_inputs(repo: Path, *args: str):
    return subprocess.run(
        [repo / "scripts/images/dev-image-inputs", *args],
        cwd=repo,
        env=_fake_git_env(repo),
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("role", ["litellm"])
def test_image_cache_inputs_are_the_actual_isolated_build_context(
    reusable_image_repo, tmp_path, role
):
    repo = reusable_image_repo
    original = _image_commit(repo)
    original_key = _image_inputs(repo, "key", role, original).stdout
    (repo / "unrelated-controller.py").write_text("changed\n")
    current = _image_commit(repo)
    assert _image_inputs(repo, "key", role, current).stdout == original_key
    assert _image_inputs(repo, "matches", role, original, current).returncode == 0
    context = tmp_path / "context"
    result = _image_inputs(repo, "prepare", role, current, str(context))
    assert result.returncode == 0, result.stderr
    assert not (context / "unrelated-controller.py").exists()
    copied = "agent_protocol/src/vonk_agent_protocol/route_activation.py"
    source = repo / copied
    assert (context / copied).read_bytes() == source.read_bytes()
    assert (context / copied).stat().st_mode & 0o777 == source.stat().st_mode & 0o777
    source.write_text(source.read_text() + "\n# changed input\n")
    changed = _image_commit(repo)
    assert _image_inputs(repo, "matches", role, original, changed).returncode != 0


@pytest.mark.parametrize(
    ("role", "lock"),
    [
        ("litellm", "python-bootstrap.lock"),
    ],
)
def test_bootstrap_lock_change_invalidates_reusable_image(
    reusable_image_repo, tmp_path, role, lock
):
    # Wrong implementation: accepting a new wheel leaves a stale image reusable.
    repo = reusable_image_repo
    owner = repo / "deploy/compose" / lock
    original = _image_commit(repo)
    context = tmp_path / "context"
    prepared = _image_inputs(repo, "prepare", role, original, str(context))
    assert prepared.returncode == 0, prepared.stderr
    assert (context / owner.relative_to(repo)).read_bytes() == owner.read_bytes()
    owner.write_text(owner.read_text() + "\n# changed wheel identity\n")
    changed = _image_commit(repo)
    assert _image_inputs(repo, "matches", role, original, changed).returncode != 0


@pytest.mark.parametrize(
    "change", ["mode", "delete", "rename", "dockerfile", "policy", "symlink", "sibling"]
)
def test_image_reuse_rejects_changed_or_unrelated_source(
    reusable_image_repo, tmp_path, change
):
    repo = reusable_image_repo
    original = _image_commit(repo)
    source = repo / "deploy/compose/litellm/entrypoint.sh"
    if change == "mode":
        source.chmod(0o644)
    elif change == "delete":
        source.unlink()
    elif change == "rename":
        source.rename(source.with_name("renamed.sh"))
    elif change == "symlink":
        source.unlink()
        source.symlink_to("/etc/passwd")
    elif change == "dockerfile":
        source.with_name("Dockerfile").write_text("FROM scratch\n")
    elif change == "policy":
        policy = repo / ".github/workflows/dev-images.yml"
        policy.write_text(policy.read_text() + "\n# changed acceptance\n")
    parent: str | None = None
    if change == "sibling":
        # Identical inputs from a sibling branch are not accepted ancestors.
        parent = original
        (repo / "first").write_text("one")
        original = _image_commit(repo, parent=parent)
        (repo / "first").unlink()
        (repo / "second").write_text("two")
    current = _image_commit(repo, parent=parent)
    assert _image_inputs(repo, "matches", "litellm", original, current).returncode != 0
    trees = [_image_tree(repo, commit) for commit in (original, current)]
    # Image labels name trees: equal isolated content is one image whatever
    # branch built it; any changed input still refuses.
    assert (_image_inputs(repo, "same-inputs", "litellm", *trees).returncode == 0) == (
        change == "sibling"
    )
    if change == "symlink":
        assert (
            _image_inputs(
                repo, "prepare", "litellm", current, str(tmp_path / "context")
            ).returncode
            != 0
        )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing",
        "signature",
        "changed",
        "platform_revision",
        "sbom",
        "digest",
    ],
)
def test_cached_image_is_reverified_before_current_run_receipt(
    reusable_image_repo, tmp_path, fault
):
    """A cached image names its build tree and is reused by content."""
    repo = reusable_image_repo
    built = _image_commit(repo)
    labels = {
        "org.opencontainers.image.revision": built,
        "org.opencontainers.image.source": "https://github.com/CarstVaartjes/vonk-forge",
    }
    labels["ai.vonkforge.source.tree"] = _image_tree(repo, built)
    if fault == "changed":
        (repo / "deploy/compose/litellm/config_supervisor.py").write_text(
            "changed smoke input\n"
        )
    else:
        (repo / "controller-change").write_text("unrelated\n")
    accepted = _image_commit(repo)
    digest = "sha256:" + "b" * 64
    cache = tmp_path / "cache"
    if fault != "missing":
        cache.mkdir()
        (cache / "image.json").write_text(
            json.dumps({"digest": digest, "build_commit": built})
        )
        (cache / "provenance.json").write_text("signed bundle fixture")
    documents = json.loads(
        (ROOT / "tests/fixtures/buildx-inspection.json")
        .read_text()
        .replace("REVISION", built)
    )
    for platform, image in documents["inspection"]["image"].items():
        image["config"]["Labels"] = dict(labels)
        if fault == "platform_revision" and platform == "linux/arm64":
            image["config"]["Labels"]["org.opencontainers.image.revision"] = "0" * 40
    if fault == "sbom":
        documents["sbom"].pop("linux/arm64")
    if fault == "digest":
        documents["inspection"]["manifest"]["digest"] = "sha256:" + "0" * 64
    tool_bin = tmp_path / "bin"
    tool_bin.mkdir()
    requests = tmp_path / "requests"
    fake = f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
with pathlib.Path({str(requests)!r}).open("a") as f: f.write(pathlib.Path(sys.argv[0]).name + " " + " ".join(args) + "\\n")
if pathlib.Path(sys.argv[0]).name == "gh":
    assert args[:2] == ["attestation", "verify"]
    if "--bundle" in args:
        assert args[args.index("--source-digest") + 1] == {built!r}
        assert args[args.index("--bundle") + 1] == {str(cache / "provenance.json")!r}
    else:
        assert args[args.index("--source-digest") + 1] == {accepted!r}
    sys.exit(1 if {fault!r} == "signature" else 0)
if args[0] == "inspect":
    print({("sha256:" + "0" * 64 if fault == "digest" else digest)!r})
else:
    print(json.dumps({documents!r}))
"""
    for name in ("gh", "skopeo", "docker"):
        (tool_bin / name).write_text(fake)
        (tool_bin / name).chmod(0o755)
    environment = {
        **os.environ,
        "PATH": f"{tool_bin}:{repo.parent / 'fake-git/bin'}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
    }
    receipt = tmp_path / "litellm.role-receipt.json"
    result = subprocess.run(
        [
            repo / "scripts/images/reuse-development-image",
            "litellm",
            accepted,
            str(cache),
            str(receipt),
            "123",
            "2",
        ],
        cwd=repo,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) == (fault in (None, "missing")), result.stderr
    assert receipt.exists() == (fault is None)
    if fault is None:
        document = json.loads(receipt.read_text())
        assert document["commit"] == accepted
        assert document["manifest_digest"] == digest
        # Current-generation tag verification must preserve original provenance,
        # while still demanding exact current-source inputs on every architecture.
        checked = subprocess.run(
            [
                repo / "scripts/images/verify-published-image",
                "litellm",
                "ghcr.io/carstvaartjes/vonk-forge-litellm",
                digest,
                "dev-sha-" + accepted,
                _image_tree(repo, accepted),
            ],
            cwd=repo,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert checked.returncode == 0, checked.stderr
        stable = subprocess.run(
            [
                "bash",
                "-c",
                step_run("validate-release-images", "Validate accepted LiteLLM image"),
            ],
            cwd=repo,
            env={
                **environment,
                "LITELLM_IMAGE": "ghcr.io/carstvaartjes/vonk-forge-litellm",
                "DEV_SOURCE": "ghcr.io/carstvaartjes/vonk-forge-litellm:dev-sha-"
                + accepted,
                "GITHUB_SHA": accepted,
                "GITHUB_REPOSITORY": "CarstVaartjes/vonk-forge",
                "IMAGE_VERSION_TAG": "v0.1.1",
                "GITHUB_OUTPUT": str(tmp_path / "stable-output"),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert stable.returncode == 0, stable.stderr
        assert (tmp_path / "stable-output").read_text() == f"digest={digest}\n"
        assert "build " not in requests.read_text()
    elif fault in {"missing", "changed"}:
        assert not requests.exists()


@pytest.mark.parametrize("workflow", ["dev-images.yml", "release-acceptance.yml"])
def test_every_published_image_build_names_its_source_tree(workflow) -> None:
    """Catches an image build without the tree label: acceptance would refuse
    it, and main could not reuse the identical image a pull request built."""
    document = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
    tree = (
        "${{ steps.metadata.outputs.tree }}"
        if workflow == "dev-images.yml"
        else "${{ needs.source.outputs.tree }}"
    )
    builds = [
        step
        for job in document["jobs"].values()
        for step in job.get("steps", [])
        if "docker/build-push-action@" in step.get("uses", "")
    ]
    assert builds
    assert any(step["with"].get("file") == "control/Dockerfile" for step in builds)
    for step in builds:
        labels = step["with"]["labels"].splitlines()
        assert f"ai.vonkforge.source.tree={tree}" in labels, step["name"]
        # The Controller also reports it, beside the commit that built it.
        if step["with"].get("file") == "control/Dockerfile":
            arguments = step["with"]["build-args"].splitlines()
            assert f"VONK_BUILD_SOURCE_TREE={tree}" in arguments, step["name"]


FREE_DISK_ACTION = "./.github/actions/free-runner-disk"
IMAGE_BUILD_COMMAND = re.compile(r"\bdocker\s+(?:buildx\s+)?build\b")


def _builds_images(step: dict[str, object]) -> bool:
    uses = str(step.get("uses", ""))
    return uses.startswith("docker/build-push-action@") or bool(
        IMAGE_BUILD_COMMAND.search(str(step.get("run", "")))
    )


def _on_x86_hosted_runner(runs_on: object) -> bool:
    """A hosted runner that may be x86: a literal ubuntu label without ``arm``,
    or a matrix expression (its x86 leg must free the disk too)."""

    label = str(runs_on)
    return "matrix." in label or (label.startswith("ubuntu") and "arm" not in label)


def test_every_image_build_on_an_x86_hosted_runner_first_frees_the_runner_disk() -> (
    None
):
    """A hosted runner's disk fills while buildx builds (no space left on
    device, buildkit ENOSPC, jobs 126463074055 and the NAS install job); the
    shared action reclaims the unused preinstalled toolchains first."""

    missing: list[str] = []
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for name, body in (yaml.safe_load(path.read_text()).get("jobs") or {}).items():
            steps = body.get("steps") or []
            if not _on_x86_hosted_runner(body.get("runs-on", "")):
                continue
            first_build = next(
                (index for index, step in enumerate(steps) if _builds_images(step)),
                None,
            )
            if first_build is None:
                continue
            if not any(
                step.get("uses") == FREE_DISK_ACTION for step in steps[:first_build]
            ):
                missing.append(f"{path.name}:{name}")
    assert missing == []


def test_a_background_disk_cleanup_is_awaited_before_the_first_image_build() -> None:
    """Catches a build that races the toolchain deletion it depends on, and a
    finish that waits for a deletion nobody started."""
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for name, body in (yaml.safe_load(path.read_text()).get("jobs") or {}).items():
            steps = body.get("steps") or []
            phases = [
                (index, (step.get("with") or {}).get("phase", "run"))
                for index, step in enumerate(steps)
                if step.get("uses") == FREE_DISK_ACTION
            ]
            starts = [index for index, phase in phases if phase == "start"]
            finishes = [index for index, phase in phases if phase == "finish"]
            where = f"{path.name}:{name}"
            assert all(any(s < f for s in starts) for f in finishes), where
            if starts:
                assert finishes, where
                first_build = next(
                    (index for index, step in enumerate(steps) if _builds_images(step)),
                    None,
                )
                if first_build is not None:
                    assert any(f < first_build for f in finishes), where


LITELLM_DOCKERFILE = "deploy/compose/litellm/Dockerfile"
LITELLM_VERIFY = "scripts/images/verify-litellm-base-signature"


def _builds_litellm(step: dict[str, Any], matrix: dict[str, Any]) -> bool:
    if not str(step.get("uses", "")).startswith("docker/build-push-action"):
        return False
    file = str(step.get("with", {}).get("file", ""))
    if file.endswith(LITELLM_DOCKERFILE):
        return True
    if "matrix." not in file:
        return False
    includes = matrix.get("include") or []
    return any(entry.get("file") == LITELLM_DOCKERFILE for entry in includes)


def test_every_litellm_build_verifies_the_locked_base_signature_first() -> None:
    """Fail closed at the security edge: any job that builds the LiteLLM
    Dockerfile (directly or through a matrix) must run the signature check in
    an earlier step that cannot be skipped or ignored."""
    sites: set[str] = set()
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        document = yaml.safe_load(path.read_text())
        for name, body in (document.get("jobs") or {}).items():
            steps = body.get("steps") or []
            matrix = (body.get("strategy") or {}).get("matrix") or {}
            for index, step in enumerate(steps):
                if not _builds_litellm(step, matrix):
                    continue
                sites.add(f"{path.name}:{name}")
                verifies = [
                    earlier
                    for earlier in steps[:index]
                    if LITELLM_VERIFY in str(earlier.get("run", ""))
                    and not earlier.get("continue-on-error")
                    and earlier.get("if") in (None, "matrix.role == 'litellm'")
                ]
                assert verifies, f"{path.name}:{name} builds LiteLLM unverified"
                installs = [
                    earlier
                    for earlier in steps[:index]
                    if earlier.get("uses") == "./.github/actions/install-cosign"
                ]
                assert installs, f"{path.name}:{name} does not install cosign"
    assert "ci.yml:nas-install" in sites


def test_litellm_signature_script_refuses_an_unpinned_reference(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "deploy/compose/trust").mkdir(parents=True)
    for relative in (
        "scripts/images/verify-litellm-base-signature",
        "scripts/ci/retry_dependency_fetch.py",
        "deploy/compose/litellm/Dockerfile",
        "deploy/compose/trust/litellm-cosign.pub",
        "deploy/compose/images.lock.json",
    ):
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / relative).read_bytes())
        destination.chmod((ROOT / relative).stat().st_mode)
    lock_path = root / "deploy/compose/images.lock.json"
    lock = json.loads(lock_path.read_text())
    called = tmp_path / "cosign-called"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    write_executable(bin_dir / "cosign", f'#!/bin/sh\necho "$@" >> {called}\n')
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "LANG": "C.UTF-8"}
    script = root / "scripts/images/verify-litellm-base-signature"

    # A reference without a digest is refused and cosign never runs.
    lock["build_bases"]["litellm"] = "ghcr.io/berriai/litellm:v1.103.0"
    lock_path.write_text(json.dumps(lock))
    refused = subprocess.run(
        [script], capture_output=True, text=True, env=env, check=False
    )
    assert refused.returncode != 0
    assert "not digest-pinned" in refused.stderr
    assert not called.exists()

    # A Dockerfile that drifts from a valid lock is refused before cosign.
    lock["build_bases"]["litellm"] = (
        "ghcr.io/berriai/litellm:v1.103.0@sha256:" + "1" * 64
    )
    lock_path.write_text(json.dumps(lock))
    drifted = subprocess.run(
        [script], capture_output=True, text=True, env=env, check=False
    )
    assert drifted.returncode != 0
    assert "differs from locked" in drifted.stderr
    assert not called.exists()

    # With the lock matching the Dockerfile, cosign is called with the key.
    upstream = re.search(
        r"(?m)^FROM (\S+) AS upstream",
        (root / "deploy/compose/litellm/Dockerfile").read_text(),
    )
    assert upstream is not None
    reference = upstream.group(1)
    lock["build_bases"]["litellm"] = reference
    lock_path.write_text(json.dumps(lock))
    accepted = subprocess.run(
        [script], capture_output=True, text=True, env=env, check=False
    )
    assert accepted.returncode == 0, accepted.stderr
    assert called.read_text().strip().endswith(reference)

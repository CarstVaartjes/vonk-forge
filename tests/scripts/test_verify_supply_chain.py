import hashlib
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from scripts.release.protocol_wheel import protocol_wheel_name

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/release/verify-supply-chain"
PUBLIC_CONTRACT_WHEEL = tomllib.loads(
    (ROOT / "control/packaging/public-contracts.lock").read_text()
)["wheel"]
INPUTS = (
    "Cargo.lock",
    "uv.lock",
    "control/web/package-lock.json",
    "control/packaging/public-contracts.lock",
    "control/Dockerfile",
    "control/pyproject.toml",
    "agent_protocol/pyproject.toml",
    "deploy/compose/images.lock.json",
    "deploy/compose/compose.yaml",
    "deploy/compose/tailscale/compose.yaml",
    "deploy/compose/litellm/Dockerfile",
    "deploy/compose/trust/litellm-cosign.pub",
    PUBLIC_CONTRACT_WHEEL,
)
SUBPROCESS_ENV = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


def _copy(tmp_path: Path) -> Path:
    target = tmp_path / "repo"
    for relative in INPUTS:
        source = ROOT / relative
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    # Use the managed CA's real source, locks and patch as its build context;
    # the stock Smallstep image is only a pinned runtime build base now.
    (target / "deploy/compose/litellm").mkdir(parents=True, exist_ok=True)
    return target


def _run(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *arguments, "--json"],
        capture_output=True,
        text=True,
        check=False,
        env=SUBPROCESS_ENV,
    )


def _result(run: subprocess.CompletedProcess[str]) -> dict[str, object]:
    return json.loads(run.stdout)


def _errors(run: subprocess.CompletedProcess[str]) -> list[str]:
    errors = _result(run)["errors"]
    assert isinstance(errors, list)
    return [str(error) for error in errors]


def test_verifier_generates_deterministic_lock_derived_evidence(tmp_path: Path) -> None:
    repository = _copy(tmp_path)
    output = tmp_path / "evidence"

    first = _run(repository, "--output-dir", str(output))
    first_manifest = (output / "manifest.json").read_bytes()
    first_sboms = {
        path.name: path.read_bytes() for path in sorted(output.glob("*.spdx.json"))
    }
    second = _run(repository, "--output-dir", str(output))

    assert first.returncode == second.returncode == 0
    assert _result(first)["ok"] is True
    assert first_manifest == (output / "manifest.json").read_bytes()
    assert first_sboms == {
        path.name: path.read_bytes() for path in sorted(output.glob("*.spdx.json"))
    }
    manifest = json.loads(first_manifest)
    assert (
        manifest["lockfiles"]["Cargo.lock"]
        == hashlib.sha256((repository / "Cargo.lock").read_bytes()).hexdigest()
    )
    assert (
        manifest["image_lock_sha256"]
        == hashlib.sha256(
            (repository / "deploy/compose/images.lock.json").read_bytes()
        ).hexdigest()
    )
    assert (
        manifest["public_contract_wheel_sha256"]
        == tomllib.loads(
            (repository / "control/packaging/public-contracts.lock").read_text()
        )["sha256"]
    )
    # One lock, one closure per member: the protocol SBOM never lists the server.
    names = {
        name: {package["name"] for package in json.loads(content)["packages"]}
        for name, content in first_sboms.items()
    }
    assert {"fastapi", "vonk-control"} <= names["control-python.spdx.json"]
    assert {"pydantic", "vonk-agent-protocol"} <= names["agent-protocol.spdx.json"]
    assert not {"fastapi", "vonk-control"} & names["agent-protocol.spdx.json"]
    assert manifest["sboms"] == {
        f"inventory/sbom/{name}": hashlib.sha256(content).hexdigest()
        for name, content in first_sboms.items()
    }
    assert not (repository / "inventory/sbom").exists()


def test_local_verification_needs_no_generated_files_or_mutation(
    tmp_path: Path,
) -> None:
    repository = _copy(tmp_path)

    result = _run(repository)

    assert result.returncode == 0
    assert _result(result)["ok"] is True
    assert not (repository / "inventory/sbom").exists()
    assert not (
        repository / "inventory/wheels" / protocol_wheel_name(repository)
    ).exists()


def test_lock_change_generates_updated_sbom_instead_of_stale_source_failure(
    tmp_path: Path,
) -> None:
    repository = _copy(tmp_path)
    output = tmp_path / "evidence"
    assert _run(repository, "--output-dir", str(output)).returncode == 0
    before = json.loads((output / "manifest.json").read_bytes())

    lock = repository / "control/web/package-lock.json"
    lock.write_text(lock.read_text() + "\n")
    changed = _run(repository, "--output-dir", str(output))
    after = json.loads((output / "manifest.json").read_bytes())

    assert changed.returncode == 0
    assert (
        after["lockfiles"]["control/web/package-lock.json"]
        != before["lockfiles"]["control/web/package-lock.json"]
    )
    assert (
        after["sboms"]["inventory/sbom/control-web.spdx.json"]
        != before["sboms"]["inventory/sbom/control-web.spdx.json"]
    )


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        (
            "release",
            "https://github.com/CarstVaartjes/vonk-forge-recipes/releases/tag/v0.0.1",
        ),
        ("sha256", "0" * 64),
    ],
)
def test_reviewed_third_party_contract_wheel_pin_fails_closed(
    tmp_path: Path, field: str, replacement: str
) -> None:
    repository = _copy(tmp_path)
    lock = repository / "control/packaging/public-contracts.lock"
    changed, count = re.subn(
        rf'(?m)^{field} = "[^"]+"$', f'{field} = "{replacement}"', lock.read_text()
    )
    assert count == 1
    lock.write_text(changed)

    result = _run(repository)

    assert result.returncode != 0
    assert "public contract" in " ".join(_errors(result))


def test_a_contract_lock_pinned_to_a_git_revision_fails_closed(tmp_path: Path) -> None:
    """The pin is a release asset by its digest; a source revision is not a pin."""

    repository = _copy(tmp_path)
    lock = repository / "control/packaging/public-contracts.lock"
    lock.write_text(lock.read_text() + f'revision = "{"1" * 40}"\n')

    result = _run(repository)

    assert result.returncode != 0
    assert "public contract" in " ".join(_errors(result))


@pytest.mark.parametrize("image", ["caddy", "postgres", "tailscale"])
def test_image_lock_rejects_floating_runtime_references(
    tmp_path: Path, image: str
) -> None:
    repository = _copy(tmp_path)
    lock_path = repository / "deploy/compose/images.lock.json"
    lock = json.loads(lock_path.read_text())
    lock["images"][image] = f"example/{image}:latest"
    lock_path.write_text(json.dumps(lock))

    result = _run(repository)

    assert result.returncode != 0
    assert f"{image} image uses a floating tag" in " ".join(_errors(result))


def test_platform_version_tags_without_digests_are_refused(tmp_path: Path) -> None:
    # Break caught: replacing a reviewed platform image with a mutable tag
    # still passed the supply-chain gate, despite the digest-pinning policy.
    repository = _copy(tmp_path)
    lock_path = repository / "deploy/compose/images.lock.json"
    lock = json.loads(lock_path.read_text())
    reference = lock["images"]["postgres"]
    tag = reference.split("@", 1)[0]
    lock["images"]["postgres"] = tag
    lock_path.write_text(json.dumps(lock))
    compose = repository / "deploy/compose/compose.yaml"
    compose.write_text(compose.read_text().replace(reference, tag))
    result = _run(repository)
    assert result.returncode != 0
    assert "postgres image requires an immutable SHA-256 digest" in " ".join(
        _errors(result)
    )


@pytest.mark.parametrize("name", ["litellm", "node", "python"])
def test_image_lock_rejects_floating_build_bases(tmp_path: Path, name: str) -> None:
    repository = _copy(tmp_path)
    lock_path = repository / "deploy/compose/images.lock.json"
    lock = json.loads(lock_path.read_text())
    lock["build_bases"][name] = f"example/{name}:latest"
    lock_path.write_text(json.dumps(lock))

    result = _run(repository)

    assert result.returncode != 0
    assert f"{name} image uses a floating tag" in " ".join(_errors(result))


@pytest.mark.parametrize("target", ["lock", "dockerfile"])
def test_litellm_dockerfile_must_match_locked_digest(
    tmp_path: Path, target: str
) -> None:
    repository = _copy(tmp_path)
    lock_path = repository / "deploy/compose/images.lock.json"
    lock = json.loads(lock_path.read_text())
    other = "sha256:" + "1" * 64
    locked = lock["build_bases"]["litellm"]
    assert _errors(_run(repository)) == []
    if target == "lock":
        lock["build_bases"]["litellm"] = locked.split("@")[0] + "@" + other
        lock_path.write_text(json.dumps(lock))
    else:
        dockerfile = repository / "deploy/compose/litellm/Dockerfile"
        text = dockerfile.read_text()
        # Drift only the last (runtime) FROM line.
        head, _, tail = text.rpartition(locked)
        dockerfile.write_text(head + locked.split("@")[0] + "@" + other + tail)

    result = _run(repository)

    assert result.returncode != 0
    assert "LiteLLM Dockerfile FROM lines are not exactly the locked" in " ".join(
        _errors(result)
    )


def test_release_image_dockerfile_path_must_match_the_reviewed_path(
    tmp_path: Path,
) -> None:
    # Wrong implementation: the verifier only checked that the Dockerfile named
    # in the lock exists, so renaming the path handed the release to another
    # build recipe without failing the supply-chain gate.
    repository = _copy(tmp_path)
    assert _errors(_run(repository)) == []
    lock_path = repository / "deploy/compose/images.lock.json"
    lock = json.loads(lock_path.read_text())
    renamed = "control/Dockerfile.renamed"
    shutil.copy2(repository / "control/Dockerfile", repository / renamed)
    for release in lock["release_images"]:
        if release["dockerfile"] == "control/Dockerfile":
            release["dockerfile"] = renamed
    lock_path.write_text(json.dumps(lock))

    result = _run(repository)

    assert result.returncode != 0
    assert (
        "API, worker, and LiteLLM release images must be explicitly version-pinned"
        in " ".join(_errors(result))
    )


def test_verifier_rejects_protocol_version_drift(tmp_path: Path) -> None:
    repository = _copy(tmp_path)
    project = repository / "agent_protocol/pyproject.toml"
    version = tomllib.loads(project.read_text())["project"]["version"]
    project.write_text(
        project.read_text().replace(f'version = "{version}"', 'version = "9.8.7"', 1)
    )

    result = _run(repository)

    assert result.returncode != 0
    assert "version" in " ".join(_errors(result))


@pytest.mark.parametrize("value", [None, [], {}])
def test_malformed_runtime_image_lock_values_fail_closed(
    tmp_path: Path, value: object
) -> None:
    repository = _copy(tmp_path)
    lock_path = repository / "deploy/compose/images.lock.json"
    lock = json.loads(lock_path.read_text())
    lock["images"]["caddy"] = value
    lock_path.write_text(json.dumps(lock))

    result = _run(repository)

    assert result.returncode != 0
    assert "caddy image is not pinned by version" in " ".join(_errors(result))


def test_generated_protocol_spdx_binds_built_wheel_checksum(tmp_path: Path) -> None:
    repository = _copy(tmp_path)
    wheel = repository / "inventory/wheels" / protocol_wheel_name(repository)
    wheel.parent.mkdir(parents=True, exist_ok=True)
    wheel.write_bytes(b"built wheel bytes")
    output = tmp_path / "evidence"

    result = _run(repository, "--output-dir", str(output))

    assert result.returncode == 0
    document = json.loads((output / "agent-protocol.spdx.json").read_bytes())
    protocol = next(
        item for item in document["packages"] if item["name"] == "vonk-agent-protocol"
    )
    checksum = hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert protocol["checksums"] == [{"algorithm": "SHA256", "checksumValue": checksum}]
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["protocol_wheel_sha256"] == checksum


def test_dockerfile_must_copy_and_install_the_protocol_wheel(tmp_path: Path) -> None:
    repository = _copy(tmp_path)
    dockerfile = repository / "control/Dockerfile"
    source = dockerfile.read_text()
    dockerfile.write_text(
        source.replace(
            "/wheels/$(scripts/release/protocol_wheel.py)",
            "/wheels/missing.whl",
        )
    )

    result = _run(repository)

    assert result.returncode != 0
    assert "standalone protocol wheel" in " ".join(_errors(result))


def test_protocol_version_bump_reaches_wheel_evidence_without_consumer_edits(
    tmp_path: Path,
) -> None:
    repository = _copy(tmp_path)
    project = repository / "agent_protocol/pyproject.toml"
    version = tomllib.loads(project.read_text())["project"]["version"]
    project.write_text(
        project.read_text().replace(f'version = "{version}"', 'version = "9.8.7"', 1)
    )
    new_name = protocol_wheel_name(repository)
    lock = repository / "uv.lock"
    lock.write_text(
        lock.read_text().replace(
            f'name = "vonk-agent-protocol"\nversion = "{version}"',
            'name = "vonk-agent-protocol"\nversion = "9.8.7"',
        )
    )
    wheel = repository / "inventory/wheels" / new_name
    wheel.write_bytes(b"new protocol wheel")
    output = tmp_path / "evidence"

    result = _run(repository, "--output-dir", str(output))

    assert result.returncode == 0, result.stdout
    document = json.loads((output / "agent-protocol.spdx.json").read_bytes())
    assert document["files"][0]["fileName"] == f"inventory/wheels/{new_name}"

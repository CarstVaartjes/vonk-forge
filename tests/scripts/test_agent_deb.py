from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import runpy
import shlex
import stat
import struct
import subprocess
import tarfile
import tomllib
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

pytestmark = [pytest.mark.linux_only, pytest.mark.needs_dpkg_deb]

ROOT = Path(__file__).resolve().parents[2]
VERSION = tomllib.loads((ROOT / "Cargo.toml").read_text())["workspace"]["package"][
    "version"
]


def baseline_version(sha12: str) -> str:
    """The acceptance baseline for this workspace, from the rule's owner."""

    owner = runpy.run_path(str(ROOT / "scripts/agent/agent-package-metadata"))
    return owner["acceptance_baseline_version"](VERSION, sha12)


BASELINE_SEMANTIC = baseline_version("0" * 12).split("~")[0]
BUILD = ROOT / "scripts/agent/build-agent-deb"
VERIFY = ROOT / "scripts/agent/verify-agent-deb"
POSTRM = ROOT / "packaging/debian/postrm"
DOCKER_FIREWALL = ROOT / "packaging/bin/vonk-forge-docker-firewall"
PACKAGE_BINARIES = (
    "vonk-agent",
    "vonk-monitor",
    "vonk-agent-helper",
    "vonk-build-egress",
    "vonk-runtime-probe",
    "oras",
)
BUILD_DIGEST = "sha256:" + "b" * 64


def _load_verifier_module():
    loader = SourceFileLoader("test_verify_agent_deb_module", str(VERIFY))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _load_builder_module():
    loader = SourceFileLoader("test_build_agent_deb_module", str(BUILD))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


BUILD_MODULE = _load_builder_module()
VERIFY_MODULE = _load_verifier_module()


def _elf_fixture(path: Path, marker: bytes, architecture: str = "linux-arm64") -> None:
    raw = bytearray(384)
    raw[:16] = b"\x7fELF\x02\x01\x01" + bytes(9)
    struct.pack_into("<H", raw, 16, 2)
    struct.pack_into(
        "<H", raw, 18, {"linux-arm64": 183, "linux-amd64": 62}[architecture]
    )
    raw[64 : 64 + len(marker)] = marker
    identity_marker = f"VONK_AGENT_BUILD_DIGEST={BUILD_DIGEST}".encode()
    raw[128 : 128 + len(identity_marker)] = identity_marker
    semantic_marker = f"VONK_AGENT_SEMANTIC_VERSION={VERSION}".encode()
    raw[256 : 256 + len(semantic_marker)] = semantic_marker
    if path.name in {"vonk-build-egress", "vonk-runtime-probe"}:
        struct.pack_into("<Q", raw, 32, 320)
        struct.pack_into("<H", raw, 54, 56)
        struct.pack_into("<H", raw, 56, 1)
        struct.pack_into("<I", raw, 320, 1)
    path.write_bytes(raw)
    path.chmod(0o555)


def _aarch64_fixture(path: Path, marker: bytes) -> None:
    _elf_fixture(path, marker)


def test_build_egress_release_binary_must_be_static(tmp_path: Path) -> None:
    path = tmp_path / "vonk-build-egress"
    _elf_fixture(path, b"proxy")
    raw = bytearray(path.read_bytes())
    struct.pack_into("<I", raw, 320, 3)
    path.chmod(0o755)
    path.write_bytes(raw)
    path.chmod(0o555)

    before = path.read_bytes()
    with pytest.raises(BUILD_MODULE.BuildError):
        BUILD_MODULE.read_release_binary(path, machine=183, require_static=True)
    assert path.read_bytes() == before
    path.chmod(0o755)
    _elf_fixture(path, b"proxy")
    accepted = BUILD_MODULE.read_release_binary(path, machine=183, require_static=True)
    assert accepted == path.read_bytes()


def _release_key(path: Path) -> None:
    result = subprocess.run(
        ["/usr/bin/openssl", "genpkey", "-algorithm", "ED25519", "-out", path],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    path.chmod(0o600)


def _build(
    output: Path,
    binaries: Path,
    key: Path,
    version: str = VERSION,
    architecture: str = "linux-arm64",
    acceptance_baseline: bool = False,
) -> subprocess.CompletedProcess[str]:
    (binaries / "oras.LICENSE").write_text("ORAS test license\n")
    command = [
        BUILD,
        "--version",
        version,
        "--architecture",
        architecture,
        "--build-digest",
        BUILD_DIGEST,
        "--release-private-key",
        key,
        "--binaries-dir",
        binaries,
        "--source-date-epoch",
        "1786060800",
        "--output-dir",
        output,
    ]
    if acceptance_baseline:
        command.append("--acceptance-baseline")
    return subprocess.run(
        command,
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _firewall_config(
    tmp_path: Path, replacement: tuple[str, str] | None = None
) -> Path:
    text = """VONK_NAS_MANAGEMENT_IP=192.0.2.231
VONK_NODE_MANAGEMENT_IP=192.0.2.211
VONK_NODE_FABRIC_IP=192.168.100.10
VONK_PEER_FABRIC_IP=192.168.100.11
VONK_ENDPOINT_HOST_PORTS=8000,8101
VONK_HOST_ENDPOINT_PORTS=8888
VONK_RENDEZVOUS_PORT=29500"""
    if replacement is not None:
        old, new = replacement
        text = text.replace(old, new)
    path = tmp_path / "docker-firewall.conf"
    path.write_text(text + "\n")
    path.chmod(0o600)
    return path


@pytest.mark.parametrize("action", ["remove", "purge"])
def test_postrm_forgets_unit_enablement_on_purge_only(
    tmp_path: Path, action: str
) -> None:
    """Catches enablement state surviving a purge, or a plain remove purging it."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    helper = bin_dir / "deb-systemd-helper"
    helper.write_text(f'#!/bin/sh\necho "$@" >> {shlex.quote(str(log))}\n')
    helper.chmod(0o755)
    environment = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    result = subprocess.run(
        ["/bin/sh", str(POSTRM), action],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines() if log.exists() else []
    if action == "remove":
        assert calls == []
    else:
        assert sorted(calls) == sorted(
            f"purge {unit}"
            for unit in (
                "vonk-forge-agent.service",
                "vonk-forge-monitor.service",
                "vonk-forge-package-helper.socket",
                "vonk-forge-docker-firewall.service",
                "vonk-forge-package-rollback.service",
            )
        )


def test_ordinary_control_verification_remains_unchanged(tmp_path: Path) -> None:
    control = tmp_path / "control"
    control.mkdir()
    for name in VERIFY_MODULE.REQUIRED_CONTROL:
        source = ROOT / f"packaging/debian/{name}"
        path = control / name
        path.write_bytes(source.read_bytes() if source.is_file() else b"")
        path.chmod(0o755 if name in {"postinst", "postrm", "prerm"} else 0o644)

    VERIFY_MODULE._verify_control(control)

    # A maintainer script that differs from its source is refused.
    original = (control / "postinst").read_bytes()
    (control / "postinst").write_bytes(original + b"adduser x\n")
    with pytest.raises(
        VERIFY_MODULE.VerificationError, match="differs from its source"
    ):
        VERIFY_MODULE._verify_control(control)
    (control / "postinst").write_bytes(original)

    (control / "preinst").write_bytes(b"#!/bin/sh\n")
    (control / "preinst").chmod(0o755)
    with pytest.raises(VERIFY_MODULE.VerificationError):
        VERIFY_MODULE._verify_control(control)


def _unsealed_build(output: Path, binaries: Path) -> subprocess.CompletedProcess[str]:
    (binaries / "oras.LICENSE").write_text("ORAS test license\n")
    return subprocess.run(
        [
            BUILD,
            "--version",
            VERSION,
            "--architecture",
            "linux-arm64",
            "--build-digest",
            BUILD_DIGEST,
            "--unsealed",
            "--binaries-dir",
            binaries,
            "--source-date-epoch",
            "1786060800",
            "--output-dir",
            output,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _seal(unsealed: Path, key: Path, output: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            ROOT / "scripts/agent/seal-agent-deb",
            "--unsealed",
            unsealed,
            "--release-private-key",
            key,
            "--output-dir",
            output,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def _members(package: Path) -> set[str]:
    listing = subprocess.run(
        ["/usr/bin/dpkg-deb", "--fsys-tarfile", package],
        capture_output=True,
        check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(listing)) as archive:
        return {member.name.removeprefix("./") for member in archive.getmembers()}


def test_sealing_the_unsealed_build_is_exactly_the_keyed_build(tmp_path: Path) -> None:
    """Catches a seal that changes anything but the trust material: publication
    must be able to seal exactly the package an earlier run built and accepted."""
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)
    keyed = tmp_path / "keyed"
    unsealed_dir = tmp_path / "unsealed"
    sealed = tmp_path / "sealed"
    assert _build(keyed, binaries, key).returncode == 0
    result = _unsealed_build(unsealed_dir, binaries)
    assert result.returncode == 0, result.stderr
    unsealed = unsealed_dir / f"vonk-forge-agent_{VERSION}_arm64.unsealed.deb"
    package_name = f"vonk-forge-agent_{VERSION}_arm64.deb"
    assert not (unsealed_dir / package_name).exists()
    trust = {
        "usr/lib/vonk-forge/release/artifact.sig",
        "usr/share/keyrings/vonk-forge-release.pub",
    }
    assert not trust & _members(unsealed)
    assert trust <= _members(keyed / package_name)

    sealing = _seal(unsealed, key, sealed)

    assert sealing.returncode == 0, sealing.stderr
    for name in (package_name, f"{package_name}.sha256", f"{package_name}.host.sig"):
        assert (sealed / name).read_bytes() == (keyed / name).read_bytes(), name


def test_main_recovers_exactly_the_packages_a_pull_request_accepted(
    tmp_path: Path,
) -> None:
    """Catches main sealing anything but the unsealed packages the pull
    request built: the recovered packages equal unsealed builds byte for byte,
    and versions outside this source's development scheme are refused."""
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    baseline_binaries = tmp_path / "baseline-binaries"
    baseline_binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(baseline_binaries / name, name.encode())
    agent = baseline_binaries / "vonk-agent"
    agent.chmod(0o755)
    agent.write_bytes(
        agent.read_bytes().replace(
            f"VONK_AGENT_SEMANTIC_VERSION={VERSION}".encode(),
            f"VONK_AGENT_SEMANTIC_VERSION={BASELINE_SEMANTIC}".encode(),
        )
    )
    agent.chmod(0o555)
    key = tmp_path / "pull-request.pem"
    _release_key(key)
    version = f"{VERSION}~dev.1792000000+gabcdefabcdef"
    baseline = baseline_version("abcdefabcdef")
    pr = tmp_path / "pr"
    assert _build(pr / "package", binaries, key, version=version).returncode == 0
    assert (
        _build(
            pr / "baseline",
            baseline_binaries,
            key,
            version=baseline,
            acceptance_baseline=True,
        ).returncode
        == 0
    )
    result = subprocess.run(
        [ROOT / "scripts/agent/reuse-agent-packages", pr, tmp_path / "unsealed"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"version={version}",
        f"arm64_package=vonk-forge-agent_{version}_arm64.deb",
        f"baseline_version={baseline}",
        f"arm64_baseline_package=vonk-forge-agent_{baseline}_arm64.deb",
    ]
    for name, built_version, is_baseline in (
        ("package", version, False),
        ("baseline", baseline, True),
    ):
        direct = tmp_path / f"direct-{name}"
        command = [
            BUILD,
            "--version",
            built_version,
            "--architecture",
            "linux-arm64",
            "--build-digest",
            BUILD_DIGEST,
            "--unsealed",
            "--binaries-dir",
            baseline_binaries if is_baseline else binaries,
            "--source-date-epoch",
            "1786060800",
            "--output-dir",
            direct,
        ]
        if is_baseline:
            command.append("--acceptance-baseline")
        assert subprocess.run(command, cwd=ROOT, check=False).returncode == 0
        unsealed = f"vonk-forge-agent_{built_version}_arm64.unsealed.deb"
        assert (tmp_path / "unsealed" / unsealed).read_bytes() == (
            direct / unsealed
        ).read_bytes()

    (pr / "package" / f"vonk-forge-agent_{version}_arm64.deb").rename(
        pr / "package" / f"vonk-forge-agent_{VERSION}_arm64.deb"
    )
    refused = subprocess.run(
        [ROOT / "scripts/agent/reuse-agent-packages", pr, tmp_path / "refused"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode != 0


def _unseal(sealed: Path, output: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            ROOT / "scripts/agent/seal-agent-deb",
            "--sealed",
            sealed,
            "--output-dir",
            output,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_unsealing_recovers_exactly_what_any_key_sealed(tmp_path: Path) -> None:
    """Catches an unseal that is not the exact inverse of the seal: main proves
    the package it publishes is the one a pull request accepted by comparing
    the unsealed bytes of both, whichever key sealed each."""
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    assert _unsealed_build(tmp_path / "unsealed", binaries).returncode == 0
    unsealed = tmp_path / f"unsealed/vonk-forge-agent_{VERSION}_arm64.unsealed.deb"
    recovered = []
    for name in ("pull-request", "production"):
        key = tmp_path / f"{name}.pem"
        _release_key(key)
        assert _seal(unsealed, key, tmp_path / name).returncode == 0
        result = _unseal(
            tmp_path / name / f"vonk-forge-agent_{VERSION}_arm64.deb",
            tmp_path / f"{name}-recovered",
        )
        assert result.returncode == 0, result.stderr
        recovered.append(
            (
                tmp_path
                / f"{name}-recovered/vonk-forge-agent_{VERSION}_arm64.unsealed.deb"
            ).read_bytes()
        )
    assert recovered == [unsealed.read_bytes()] * 2


def test_unsealing_refuses_unsealed_input_and_exposes_any_other_change(
    tmp_path: Path,
) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)
    assert _unsealed_build(tmp_path / "unsealed", binaries).returncode == 0
    unsealed = tmp_path / f"unsealed/vonk-forge-agent_{VERSION}_arm64.unsealed.deb"
    assert _unseal(unsealed, tmp_path / "refused").returncode != 0
    # A package built from other bytes never unseals to the accepted package.
    (binaries / "vonk-monitor").unlink()
    _aarch64_fixture(binaries / "vonk-monitor", b"another monitor")
    assert _build(tmp_path / "other", binaries, key).returncode == 0
    result = _unseal(
        tmp_path / f"other/vonk-forge-agent_{VERSION}_arm64.deb", tmp_path / "recovered"
    )
    assert result.returncode == 0, result.stderr
    assert (
        tmp_path / f"recovered/vonk-forge-agent_{VERSION}_arm64.unsealed.deb"
    ).read_bytes() != unsealed.read_bytes()


def test_an_unsealed_package_is_never_accepted_and_never_sealed_twice(
    tmp_path: Path,
) -> None:
    """Fail closed: without trust material the verifier refuses the package,
    and a package that already carries trust material cannot be re-sealed."""
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)
    assert _unsealed_build(tmp_path / "unsealed", binaries).returncode == 0
    unsealed = tmp_path / f"unsealed/vonk-forge-agent_{VERSION}_arm64.unsealed.deb"
    verified = subprocess.run(
        [VERIFY, "--json", unsealed],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified.returncode != 0
    assert _build(tmp_path / "keyed", binaries, key).returncode == 0
    resealed = tmp_path / "resealed.unsealed.deb"
    resealed.write_bytes(
        (tmp_path / f"keyed/vonk-forge-agent_{VERSION}_arm64.deb").read_bytes()
    )
    refused = _seal(resealed, key, tmp_path / "out")
    assert refused.returncode != 0
    assert "must not carry trust material" in refused.stderr
    assert not (tmp_path / "out/resealed.deb").exists()


def test_builder_produces_reproducible_verified_arm64_deb(tmp_path: Path) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)
    first = tmp_path / "first"
    second = tmp_path / "second"

    first_result = _build(first, binaries, key)
    second_result = _build(second, binaries, key)

    assert first_result.returncode == 0, first_result.stderr
    assert second_result.returncode == 0, second_result.stderr
    package_name = f"vonk-forge-agent_{VERSION}_arm64.deb"
    first_deb = first / package_name
    second_deb = second / package_name
    assert first_deb.read_bytes() == second_deb.read_bytes()
    assert stat.S_IMODE(first_deb.stat().st_mode) == 0o644
    sidecar = (first / f"{package_name}.sha256").read_text().strip()
    assert (
        sidecar
        == f"{hashlib.sha256(first_deb.read_bytes()).hexdigest()}  {package_name}"
    )
    package_signature = (first / f"{package_name}.host.sig").read_text().strip()
    assert re.fullmatch(r"[0-9a-f]{128}", package_signature)
    public_key = tmp_path / "release.pub"
    signature = tmp_path / "package.sig"
    claims = tmp_path / "package.claims"
    subprocess.run(
        ["/usr/bin/openssl", "pkey", "-in", key, "-pubout", "-out", public_key],
        check=True,
    )
    signature.write_bytes(bytes.fromhex(package_signature))
    claims.write_bytes(
        b"VONK-HOST-ARTIFACT-V1\x00deb\x00"
        + hashlib.sha256(first_deb.read_bytes()).digest()
    )
    verified_signature = subprocess.run(
        [
            "/usr/bin/openssl",
            "pkeyutl",
            "-verify",
            "-pubin",
            "-inkey",
            public_key,
            "-rawin",
            "-in",
            claims,
            "-sigfile",
            signature,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified_signature.returncode == 0, verified_signature.stderr

    verified = subprocess.run(
        [VERIFY, "--json", first_deb],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr or verified.stdout
    assert '"ok": true' in verified.stdout

    control = tmp_path / "control"
    extracted = subprocess.run(
        ["/usr/bin/dpkg-deb", "--control", first_deb, control],
        capture_output=True,
        text=True,
        check=False,
    )
    assert extracted.returncode == 0, extracted.stderr
    assert not (control / "preinst").exists()
    fields = subprocess.run(
        ["/usr/bin/dpkg-deb", "--field", first_deb, "Depends"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "curl" in fields
    assert "apparmor" in fields
    assert "crun" in fields
    assert "podman" in fields
    assert "util-linux" in fields
    assert "uidmap" in fields
    assert "iptables" in fields
    assert "iproute2" in fields
    payload = tmp_path / "payload"
    subprocess.run(["/usr/bin/dpkg-deb", "--extract", first_deb, payload], check=True)
    assert (payload / "etc/vonk-forge-agent/containers-storage.conf").is_file()
    assert not (payload / "etc/vonk-forge-agent/agent.toml").exists()
    assert (control / "conffiles").read_text().splitlines() == [
        "/etc/vonk-forge-agent/containers-storage.conf"
    ]
    agent = payload / "usr/lib/vonk-forge/vonk-agent"
    assert agent.is_file()
    assert stat.S_IMODE(agent.stat().st_mode) == 0o555
    assert not (
        payload / "usr/lib/vonk-forge/vonk-forge-package-upgrade-recover"
    ).exists()
    seccomp = payload / "usr/lib/vonk-forge/workload-seccomp.json"
    assert (
        seccomp.read_bytes() == (ROOT / "packaging/seccomp/workload.json").read_bytes()
    )
    assert stat.S_IMODE(seccomp.stat().st_mode) == 0o644
    oras = payload / "usr/lib/vonk-forge/oras"
    assert oras.is_file()
    assert stat.S_IMODE(oras.stat().st_mode) == 0o555
    oras_license = payload / "usr/share/doc/vonk-forge-agent/oras-LICENSE"
    assert oras_license.read_text() == "ORAS test license\n"
    assert stat.S_IMODE(oras_license.stat().st_mode) == 0o644
    moby_license = payload / "usr/share/doc/vonk-forge-agent/moby-seccomp-LICENSE"
    assert (
        moby_license.read_bytes() == (ROOT / "packaging/seccomp/LICENSE").read_bytes()
    )
    assert stat.S_IMODE(moby_license.stat().st_mode) == 0o644
    cyclone = json.loads(
        (payload / "usr/share/doc/vonk-forge-agent/sbom.cdx.json").read_text()
    )
    oras_component = next(
        component
        for component in cyclone["components"]
        if component.get("name") == "oras"
    )
    assert oras_component["version"] == "1.3.4"
    assert oras_component["hashes"] == [
        {"alg": "SHA-256", "content": hashlib.sha256(oras.read_bytes()).hexdigest()}
    ]
    assert not (payload / "usr/lib/vonk-forge/release/vonk-agent").exists()
    assert not (payload / "usr/lib/vonk-forge/vonk-agent-supervisor").exists()
    assert not (
        payload / "lib/systemd/system/vonk-forge-agent-supervisor.service"
    ).exists()
    assert not (payload / "var/lib/vonk-forge/slots").exists()
    assert not (payload / "usr/bin/vonk-agent-upgrade").exists()
    unit = (payload / "lib/systemd/system/vonk-forge-agent.service").read_text()
    assert (
        "ExecStart=/usr/lib/vonk-forge/vonk-agent "
        "--config /etc/vonk-forge-agent/agent.toml run"
    ) in unit.splitlines()
    assert "supervisor" not in unit
    assert "slot" not in unit
    assert "activation-challenge" not in unit
    assert "Environment=HOME=/var/lib/vonk-forge-agent" in unit
    assert "Environment=XDG_CONFIG_HOME=/var/lib/vonk-forge-agent/.config" in unit
    assert "Environment=XDG_RUNTIME_DIR=/run/vonk-forge-agent" in unit
    assert "ProtectControlGroups=yes" in unit
    # The rootless OCI runtime must set the hostname inside each build's private UTS
    # namespace. The dedicated service user still has no ambient host
    # capability, so ProtectHostname would only break container creation.
    assert "ProtectHostname=no" in unit
    assert "ProtectHome=no" in unit
    assert "InaccessiblePaths=/home /root -/run/docker.sock" in unit
    assert "BindReadOnlyPaths=/run/user" not in unit
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK" in unit
    assert (
        "ReadWritePaths=/var/lib/vonk-forge-agent /var/lib/vonk-forge/incoming "
        "/run/vonk-forge-agent"
    ) in unit
    assert "RestrictNamespaces=user mnt pid ipc uts cgroup net" in unit
    assert "ProtectProc=default" in unit
    assert "ProcSubset=all" in unit
    assert "DeviceAllow=/dev/fuse rw" in unit
    assert "DeviceAllow=char-nvidia-caps rw" in unit
    assert "PrivateDevices=no" in unit
    assert "DeviceAllow=/dev/char/195:0 rw" in unit
    assert "Delegate=yes" in unit
    assert "RestrictSUIDSGID=yes" not in unit
    assert "NoNewPrivileges=no" in unit
    assert (
        "CapabilityBoundingSet=CAP_DAC_OVERRIDE CAP_SETGID CAP_SETUID CAP_SYS_ADMIN"
        in unit
    )
    helper_socket = (
        payload / "lib/systemd/system/vonk-forge-package-helper.socket"
    ).read_text()
    assert (
        "ListenStream=/run/vonk-forge-package-helper/package-helper.sock"
        in helper_socket.splitlines()
    )
    assert "DirectoryMode=0711" in helper_socket.splitlines()
    firewall = payload / "usr/lib/vonk-forge/vonk-forge-docker-firewall"
    assert firewall.is_file()
    assert os.access(firewall, os.X_OK)
    firewall_unit = (
        payload / "lib/systemd/system/vonk-forge-docker-firewall.service"
    ).read_text()
    assert "Requires=docker.service" in firewall_unit
    assert "PartOf=docker.service" in firewall_unit
    assert "Before=vonk-forge-package-helper.service" in firewall_unit
    assert "CapabilityBoundingSet=CAP_NET_ADMIN" in firewall_unit
    assert "RestrictAddressFamilies=AF_UNIX AF_NETLINK" in firewall_unit
    assert "PrivateNetwork=yes" not in firewall_unit
    # The sandboxed unit cannot load xt_owner, so "+" runs the modprobe outside
    # it on every start (boot included) and on the upgrade's reload.
    assert "ExecStartPre=+-/usr/sbin/modprobe xt_owner" in firewall_unit
    assert "ExecReload=+-/usr/sbin/modprobe xt_owner" in firewall_unit
    helper_unit = (
        payload / "lib/systemd/system/vonk-forge-package-helper.service"
    ).read_text()
    assert "Type=exec" in helper_unit.splitlines()
    assert "Type=simple" not in helper_unit.splitlines()
    assert "ExecStart=/usr/lib/vonk-forge/vonk-agent-helper" in helper_unit.splitlines()
    assert "Requires=vonk-forge-docker-firewall.service" in helper_unit
    assert "After=" in helper_unit
    assert "vonk-forge-docker-firewall.service" in helper_unit
    assert "PrivateNetwork=yes" not in helper_unit
    assert "IPAddressDeny=any" in helper_unit
    assert "RestrictAddressFamilies=AF_UNIX AF_NETLINK" in helper_unit
    assert "RuntimeDirectory=vonk-forge-package-candidates" in helper_unit.splitlines()
    assert "RuntimeDirectoryMode=0700" in helper_unit.splitlines()
    assert "RuntimeDirectoryPreserve=restart" in helper_unit.splitlines()
    assert "RuntimeDirectory=vonk-forge-package-helper" not in helper_unit.splitlines()
    assert (
        "ReadWritePaths=-/sys/fs/cgroup/system.slice -/sys/fs/cgroup/docker"
        in helper_unit.splitlines()
    )
    # Only the page-cache drop and memory compaction are writable under
    # ProtectKernelTunables.
    assert "ReadWritePaths=-/proc/sys/vm/drop_caches" in helper_unit.splitlines()
    assert "ReadWritePaths=-/proc/sys/vm/compact_memory" in helper_unit.splitlines()
    assert "ProtectKernelTunables=yes" in helper_unit.splitlines()
    # Reject broader capability sets, including a second additive directive
    # that leaves the expected line intact (the former substring check missed it).
    helper_path = payload / "lib/systemd/system/vonk-forge-package-helper.service"
    for broadened in (
        helper_unit.replace(
            "CAP_SYS_ADMIN CAP_CHOWN", "CAP_SYS_PTRACE CAP_SYS_ADMIN CAP_CHOWN"
        ),
        helper_unit.replace(
            "AmbientCapabilities=",
            "CapabilityBoundingSet=CAP_SYS_PTRACE\nAmbientCapabilities=",
        ),
        helper_unit.replace(
            "AmbientCapabilities=", "CapabilityBoundingSet=\nAmbientCapabilities="
        ),
    ):
        helper_path.write_text(broadened)
        with pytest.raises(
            VERIFY_MODULE.VerificationError, match="helper capability boundary"
        ):
            VERIFY_MODULE._verify_payload(payload, control, "arm64")
    helper_path.write_text(helper_unit)
    # swapon/swapoff for the managed swap file, and no other widening.
    assert "SystemCallFilter=@swap" in helper_unit.splitlines()
    for widened in (
        helper_unit.replace("SystemCallFilter=@swap", "SystemCallFilter=@swap @mount"),
        helper_unit.replace(
            "SystemCallFilter=@swap", "SystemCallFilter=@swap\nSystemCallFilter=@debug"
        ),
        helper_unit.replace("SystemCallFilter=@swap\n", ""),
    ):
        helper_path.write_text(widened)
        with pytest.raises(
            VERIFY_MODULE.VerificationError, match="helper system-call boundary"
        ):
            VERIFY_MODULE._verify_payload(payload, control, "arm64")
    helper_path.write_text(helper_unit)
    assert "AF_INET" not in helper_unit
    assert (
        "ReadWritePaths=/usr/share/keyrings /usr/share/doc/vonk-forge-agent"
        in helper_unit.splitlines()
    )
    assert "ReadWritePaths=/usr/share" not in helper_unit.splitlines()
    assert "ReadWritePaths=/usr" not in helper_unit.splitlines()
    assert (
        "ignore_chown_errors"
        not in (payload / "etc/vonk-forge-agent/containers-storage.conf").read_text()
    )


@pytest.mark.parametrize(
    ("architecture", "debian_architecture", "machine"),
    [("linux-arm64", "arm64", 183), ("linux-amd64", "amd64", 62)],
)
def test_builder_and_verifier_make_each_architecture_a_real_package_output(
    tmp_path: Path,
    architecture: str,
    debian_architecture: str,
    machine: int,
) -> None:
    binaries = tmp_path / architecture
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _elf_fixture(binaries / name, name.encode(), architecture)
    key = tmp_path / f"{architecture}.pem"
    _release_key(key)
    output = tmp_path / f"dist-{architecture}"

    built = _build(output, binaries, key, architecture=architecture)

    assert built.returncode == 0, built.stderr
    package = output / f"vonk-forge-agent_{VERSION}_{debian_architecture}.deb"
    assert package.is_file()
    verified = subprocess.run(
        [VERIFY, "--json", package],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr or verified.stdout
    assert (
        subprocess.run(
            ["/usr/bin/dpkg-deb", "--field", package, "Architecture"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == debian_architecture
    )
    payload = tmp_path / f"payload-{architecture}"
    subprocess.run(["/usr/bin/dpkg-deb", "--extract", package, payload], check=True)
    for name in PACKAGE_BINARIES:
        raw = (payload / f"usr/lib/vonk-forge/{name}").read_bytes()
        assert struct.unpack_from("<H", raw, 18)[0] == machine


def test_builder_enforces_cargo_and_package_semantic_version_consistency(
    tmp_path: Path,
) -> None:
    cargo_version = tomllib.loads((ROOT / "Cargo.toml").read_text())["workspace"][
        "package"
    ]["version"]
    mismatched = "99.0.0" if cargo_version != "99.0.0" else "98.0.0"
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)

    result = _build(tmp_path / "dist", binaries, key, mismatched)

    assert result.returncode == 2
    assert "does not match Cargo semantic version" in result.stderr


def test_builder_allows_only_an_explicit_lower_acceptance_baseline(
    tmp_path: Path,
) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    agent = binaries / "vonk-agent"
    agent.chmod(0o755)
    agent.write_bytes(
        agent.read_bytes().replace(
            f"VONK_AGENT_SEMANTIC_VERSION={VERSION}".encode(),
            f"VONK_AGENT_SEMANTIC_VERSION={BASELINE_SEMANTIC}".encode(),
        )
    )
    agent.chmod(0o555)
    key = tmp_path / "release.pem"
    _release_key(key)
    version = baseline_version("0123456789ab")

    result = _build(
        tmp_path / "dist",
        binaries,
        key,
        version,
        acceptance_baseline=True,
    )

    assert result.returncode == 0, result.stderr
    package = tmp_path / f"dist/vonk-forge-agent_{version}_arm64.deb"
    assert package.is_file()
    assert (
        subprocess.run(
            ["/usr/bin/dpkg-deb", "--field", package, "Version"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        == version
    )
    verified = subprocess.run(
        [VERIFY, "--json", package],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert verified.returncode == 0, verified.stderr or verified.stdout
    assert json.loads(verified.stdout) == {
        "architecture": "arm64",
        "ok": True,
        "package": "vonk-forge-agent",
        "sha256": hashlib.sha256(package.read_bytes()).hexdigest(),
        "version": version,
    }


def test_builder_rejects_a_build_digest_that_is_not_embedded_in_the_agent(
    tmp_path: Path,
) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)

    result = subprocess.run(
        [
            BUILD,
            "--version",
            VERSION,
            "--architecture",
            "linux-arm64",
            "--build-digest",
            "sha256:" + "c" * 64,
            "--release-private-key",
            key,
            "--binaries-dir",
            binaries,
            "--source-date-epoch",
            "1786060800",
            "--output-dir",
            tmp_path / "dist",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "embedded build digest" in result.stderr


def test_builder_rejects_an_agent_with_a_different_embedded_semantic_version(
    tmp_path: Path,
) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    agent = binaries / "vonk-agent"
    agent.chmod(0o755)
    agent.write_bytes(
        agent.read_bytes().replace(
            f"VONK_AGENT_SEMANTIC_VERSION={VERSION}".encode(),
            b"VONK_AGENT_SEMANTIC_VERSION=9.9.9",
        )
    )
    agent.chmod(0o555)
    key = tmp_path / "release.pem"
    _release_key(key)

    result = _build(tmp_path / "dist", binaries, key)

    assert result.returncode == 2
    assert "embedded semantic version" in result.stderr


def test_workload_seccomp_is_the_pinned_docker_default_plus_io_uring() -> None:
    # moby/moby docker-v29.6.2 (3d80467678f6), vendored moby/profiles/seccomp
    # v0.2.3 default.json, byte for byte.
    vendored = (ROOT / "packaging/seccomp/moby-default.json").read_bytes()
    assert hashlib.sha256(vendored).hexdigest() == (
        "536529b665dd0972c37bfb569f5d4ac8a53592e7b00752bc39ff063ca9864c74"
    )
    expected = json.loads(vendored)
    expected["syscalls"].append(
        {
            "names": ["io_uring_enter", "io_uring_register", "io_uring_setup"],
            "action": "SCMP_ACT_ALLOW",
        }
    )
    assert (
        json.loads((ROOT / "packaging/seccomp/workload.json").read_text()) == expected
    )


def test_docker_firewall_filters_the_uid_every_workload_runs_as() -> None:
    """Catches the firewall naming a uid no workload container runs as."""
    script = DOCKER_FIREWALL.read_text()
    uid = re.search(r"^workload_uid=(\d+)$", script, re.MULTILINE)
    assert uid is not None
    for path, pattern in (
        (
            "control/src/vonk_control/runtime/adapters.py",
            r'ADAPTER_IMAGE_USER = "(\d+):',
        ),
        ("control/src/vonk_control/harnesses/canonical.py", r'user="(\d+):'),
    ):
        found = re.search(pattern, (ROOT / path).read_text())
        assert found is not None
        assert found.group(1) == uid.group(1)


def test_docker_firewall_rejects_missing_site_configuration(tmp_path: Path) -> None:
    result = subprocess.run(
        [DOCKER_FIREWALL, "--config", tmp_path / "missing.conf", "check"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "site configuration" in result.stderr


def test_docker_firewall_requires_explicit_host_endpoint_authority(
    tmp_path: Path,
) -> None:
    config = _firewall_config(tmp_path)

    accepted = subprocess.run(
        [DOCKER_FIREWALL, "--config", config, "check-host-port", "8888"],
        capture_output=True,
        text=True,
        check=False,
    )
    rejected = subprocess.run(
        [DOCKER_FIREWALL, "--config", config, "check-host-port", "9999"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert accepted.returncode != 64
    assert rejected.returncode != 0
    assert "not authorized" in rejected.stderr


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("192.0.2.211", "192.0.002.211", "invalid IPv4"),
        ("8000,8101", "8000,8000", "must be unique"),
        ("VONK_RENDEZVOUS_PORT=29500", "VONK_RENDEZVOUS_PORT=8000", "must differ"),
        (
            "VONK_ENDPOINT_HOST_PORTS=8000,8101",
            "VONK_UNKNOWN=1",
            "unknown or malformed",
        ),
    ],
)
def test_docker_firewall_rejects_noncanonical_site_policy(
    tmp_path: Path, old: str, new: str, message: str
) -> None:
    config = _firewall_config(tmp_path, (old, new))

    result = subprocess.run(
        [DOCKER_FIREWALL, "--config", config, "check"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert message in result.stderr


def test_verifier_rejects_tampered_release_sidecar(tmp_path: Path) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)
    output = tmp_path / "dist"
    result = _build(output, binaries, key)
    assert result.returncode == 0, result.stderr
    deb = output / f"vonk-forge-agent_{VERSION}_arm64.deb"
    (output / f"{deb.name}.sha256").write_text(f"{'0' * 64}  {deb.name}\n")

    verified = subprocess.run(
        [VERIFY, "--json", deb],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert verified.returncode == 1
    assert "sidecar is invalid" in verified.stdout


def test_verifier_rejects_tampered_host_package_signature(tmp_path: Path) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)
    output = tmp_path / "dist"
    result = _build(output, binaries, key)
    assert result.returncode == 0, result.stderr
    deb = output / f"vonk-forge-agent_{VERSION}_arm64.deb"
    (output / f"{deb.name}.host.sig").write_text(f"{'0' * 128}\n")

    verified = subprocess.run(
        [VERIFY, "--json", deb],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert verified.returncode == 1
    assert "required command rejected input" in verified.stdout


def test_builder_accepts_cargo_hardlinked_release_binary(tmp_path: Path) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    # Cargo can materialize release outputs as hardlinks on the runner's
    # filesystem. The builder must bind and verify the inode, not reject a
    # valid native build because its link count is greater than one.
    alias = tmp_path / "cargo-artifact-cache.bin"
    os.link(binaries / "vonk-agent", alias)
    key = tmp_path / "release.pem"
    _release_key(key)

    result = _build(tmp_path / "dist", binaries, key)

    assert result.returncode == 0, result.stderr


def test_builder_rejects_symlinked_release_key(tmp_path: Path) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)
    linked_key = tmp_path / "linked-release.pem"
    linked_key.symlink_to(key)

    result = _build(tmp_path / "dist", binaries, linked_key)

    assert result.returncode == 2
    assert "private key permissions are unsafe" in result.stderr


def test_builder_accepts_exact_derived_development_version(tmp_path: Path) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)
    version = f"{VERSION}~dev.1786300000+g0123456789ab"

    result = _build(tmp_path / "dist", binaries, key, version)

    assert result.returncode == 0, result.stderr
    package = tmp_path / "dist" / f"vonk-forge-agent_{version}_arm64.deb"
    assert package.is_file()
    verified = subprocess.run(
        [VERIFY, "--json", package],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert verified.returncode == 0, verified.stderr


@pytest.mark.parametrize(
    "version",
    [
        "0.1.0-rc.1",
        "0.1.0+build.1",
        "0.1.0~devX1786300000+g0123456789ab",
        "0.1.0~dev.1786300000+g0123456789abc",
        "0.1.0~dev.1786300000+g0123456789AB",
        "0.1.0~dev.4102444801+g0123456789ab",
    ],
)
def test_builder_rejects_noncanonical_package_versions(
    tmp_path: Path, version: str
) -> None:
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    for name in PACKAGE_BINARIES:
        _aarch64_fixture(binaries / name, name.encode())
    key = tmp_path / "release.pem"
    _release_key(key)

    result = _build(tmp_path / "dist", binaries, key, version)

    assert result.returncode == 2
    assert "version is not canonical package version" in result.stderr


def test_helper_sandbox_lets_dpkg_maintainer_scripts_record_unit_enablement() -> None:
    """dpkg runs deb-systemd-helper inside the helper unit's sandbox.

    Catches a strict sandbox that leaves Debian's enablement state read-only,
    which made every upgrade's postinst fail on "Read-only file system" while
    the package itself installed.
    """

    unit = (
        Path(__file__).resolve().parents[2]
        / "packaging/systemd/vonk-forge-package-helper.service"
    ).read_text()
    assert "ProtectSystem=strict" in unit.splitlines()
    writable = {
        path.lstrip("-")
        for line in unit.splitlines()
        if line.startswith("ReadWritePaths=")
        for path in line.partition("=")[2].split()
    }
    assert "/var/lib/systemd/deb-systemd-helper-enabled" in writable
    assert "/var/lib/systemd/deb-systemd-helper-masked" in writable
    assert "/var/lib/systemd" not in writable

"""Validate acceptance evidence and sign the accepted generation."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from candidate_payload import PayloadError, payload_digest
from spark_lifecycle_contract import GATES as SPARK_GATES
from spark_lifecycle_contract import ContractError as SparkContractError
from spark_lifecycle_contract import recompute_publication_graphs, validate_lifecycle

from publication.common import (
    INSTALLER_PUBLICATION_SCHEMA_VERSION,
    MAX_EVIDENCE_BYTES,
    ROOT,
    SEMVER,
    SHA256,
    SOURCE_SHA,
    VERSION,
    PublicationError,
    _canonical,
    _safe_bytes,
    _safe_json,
    _sign,
    _signing_public_key,
    _verify_signature,
    _write,
)
from publication.rclone import _rclone_bytes

ACCEPTANCE_REPLAY_TIMEOUT = 30

ACCEPTANCE_GATES = {
    "compose_compatibility_lower",
    "compose_compatibility_ugreen",
    "compose_default",
    "nas_site_secret_preservation",
    "nas_workstation",
    "spark_arm64",
    "spark_job",
    "spark_pairing",
    "spark_renewal",
}

NAS_GATES = {
    "compose_compatibility_lower",
    "compose_compatibility_ugreen",
    "compose_default",
    "nas_site_secret_preservation",
    "nas_workstation",
}

NAS_ACCEPTANCE_LANES = {"docker-29.4.3", "native"}


def nas_acceptance_modes(*, test_mode: bool) -> dict[str, str]:
    # PR acceptance has no tailnet credentials. This only selects the evidence
    # expected by the run-local signer; release acceptance still requires full.
    return {"docker-29.4.3": "disabled", "native": "disabled" if test_mode else "full"}


def _validate_evidence(
    document: dict[str, Any],
    channel: str,
    version: str,
    source_sha: str,
    generation: str,
) -> None:
    if document.get("status") != "accepted":
        raise PublicationError("evidence is not accepted")
    if set(document) != {
        "channel",
        "gates",
        "generation",
        "issued_at",
        "run_id",
        "schema_version",
        "source_sha",
        "status",
        "version",
    }:
        raise PublicationError("accepted evidence is invalid")
    if (
        document.get("schema_version") != 2
        or document.get("channel") != channel
        or document.get("version") != version
        or document.get("source_sha") != source_sha
        or document.get("generation") != generation
    ):
        raise PublicationError(
            "accepted evidence does not match the candidate generation"
        )
    issued_at = document.get("issued_at")
    run_id = document.get("run_id")
    now = int(time.time())
    if (
        not isinstance(issued_at, int)
        or not now - 24 * 60 * 60 <= issued_at <= now + 5 * 60
        or not isinstance(run_id, int)
        or run_id <= 0
    ):
        raise PublicationError("accepted evidence authority is invalid")
    gates = document.get("gates")
    if (
        not isinstance(gates, dict)
        or set(gates) != ACCEPTANCE_GATES
        or not all(value is True for value in gates.values())
    ):
        raise PublicationError("accepted evidence gates are incomplete")


def _acceptance_public_key(path: Path, expected_fingerprint: str) -> bytes:
    if SHA256.fullmatch(expected_fingerprint) is None:
        raise PublicationError("acceptance public key fingerprint is invalid")
    public_key = _safe_bytes(path, "acceptance public key", 16 * 1024)
    description = subprocess.run(
        ["openssl", "pkey", "-pubin", "-in", path, "-text", "-noout"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    encoded = subprocess.run(
        ["openssl", "pkey", "-pubin", "-in", path, "-outform", "DER"],
        cwd=ROOT,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if (
        description.returncode != 0
        or not re.search(r"Public-Key: \((?:2048|3072|4096) bit\)", description.stdout)
        or encoded.returncode != 0
        or hashlib.sha256(encoded.stdout).hexdigest() != expected_fingerprint
    ):
        raise PublicationError("acceptance public key is invalid")
    return public_key


def _validate_signed_evidence(
    arguments: argparse.Namespace, plan: dict[str, Any]
) -> tuple[bytes, bytes, bytes]:
    evidence_raw = _safe_bytes(
        arguments.accepted_evidence, "accepted evidence", MAX_EVIDENCE_BYTES
    )
    evidence = _safe_json(arguments.accepted_evidence, "accepted evidence")
    _validate_evidence(
        evidence,
        plan["channel"],
        plan["version"],
        plan["source_sha"],
        plan["generation"],
    )
    signature_raw = _safe_bytes(
        arguments.accepted_evidence_signature,
        "accepted evidence signature",
        16 * 1024,
    )
    if not signature_raw.endswith(b"\n") or signature_raw.count(b"\n") != 1:
        raise PublicationError("accepted evidence signature is invalid")
    try:
        signature = base64.b64decode(signature_raw.strip(), validate=True)
    except ValueError as error:
        raise PublicationError("accepted evidence signature is invalid") from error
    if not signature:
        raise PublicationError("accepted evidence signature is invalid")
    public_key = _acceptance_public_key(
        arguments.acceptance_public_key,
        arguments.acceptance_public_key_sha256,
    )
    _verify_signature(public_key, evidence_raw, signature, "accepted evidence")
    return evidence_raw, signature_raw, public_key


def _reused_acceptance(arguments: argparse.Namespace):
    """The identity of a pull request candidate whose Spark evidence applies.

    Only a candidate with exactly this candidate's payload qualifies
    (scripts/release/candidate_payload.py); its own publication graph is recomputed
    from its objects, so its Spark reports are validated exactly as this
    candidate's own would be.
    """
    fields = (
        arguments.reuse_candidate_release,
        arguments.reuse_baseline_release,
        arguments.reuse_object_root,
        arguments.reuse_source_sha,
        arguments.reuse_generation,
        arguments.reuse_run_id,
    )
    if all(field is None for field in fields) and not arguments.reuse_gate_report:
        return None
    if (
        any(field is None for field in fields)
        or not arguments.reuse_gate_report
        or SOURCE_SHA.fullmatch(arguments.reuse_source_sha) is None
        or SHA256.fullmatch(arguments.reuse_generation) is None
        or arguments.reuse_run_id <= 0
        or arguments.reuse_generation == arguments.generation
    ):
        raise PublicationError("reused acceptance identity is invalid")
    try:
        graphs = recompute_publication_graphs(
            candidate_release=arguments.reuse_candidate_release,
            baseline_release=arguments.reuse_baseline_release,
            object_root=arguments.reuse_object_root,
            channel=arguments.channel,
            version=arguments.version,
            source_sha=arguments.reuse_source_sha,
            generation=arguments.reuse_generation,
        )
        reused = payload_digest(
            arguments.reuse_candidate_release, arguments.reuse_object_root
        )
        current = payload_digest(arguments.candidate_release, arguments.object_root)
    except (SparkContractError, PayloadError, OSError, KeyError, TypeError) as error:
        raise PublicationError(f"reused candidate is invalid: {error}") from error
    if reused != current:
        raise PublicationError(
            "the reused acceptance is for another payload than this candidate"
        )
    return {
        "source_sha": arguments.reuse_source_sha,
        "generation": arguments.reuse_generation,
        "run_id": arguments.reuse_run_id,
        "graphs": graphs,
    }


def accept(arguments: argparse.Namespace) -> None:
    if (
        VERSION.fullmatch(arguments.version) is None
        or SOURCE_SHA.fullmatch(arguments.source_sha) is None
        or SHA256.fullmatch(arguments.generation) is None
        or arguments.run_id <= 0
        or (
            arguments.channel == "stable"
            and SEMVER.fullmatch(arguments.version) is None
        )
    ):
        raise PublicationError("acceptance identity is invalid")
    _signing_public_key(arguments.signing_key, arguments.signing_public_key)
    if not arguments.gate_report:
        raise PublicationError("behavioral acceptance gates are incomplete")
    try:
        authority_graphs = recompute_publication_graphs(
            candidate_release=arguments.candidate_release,
            baseline_release=arguments.baseline_release,
            object_root=arguments.object_root,
            channel=arguments.channel,
            version=arguments.version,
            source_sha=arguments.source_sha,
            generation=arguments.generation,
        )
    except SparkContractError as error:
        raise PublicationError(
            f"candidate publication graph is invalid: {error}"
        ) from error

    # A pull request run that accepted a candidate with this exact payload
    # stands for its Spark evidence; NAS evidence is always this run's own.
    reuse = _reused_acceptance(arguments)
    reports = [(path, None) for path in arguments.gate_report]
    if reuse is not None:
        reports += [(path, reuse) for path in arguments.reuse_gate_report]

    observed: set[str] = set()
    observed_spark_platforms: set[str] = set()
    for path, reused in reports:
        identity = reused or {
            "source_sha": arguments.source_sha,
            "generation": arguments.generation,
            "run_id": arguments.run_id,
            "graphs": authority_graphs,
        }
        report = _safe_json(path, "behavioral gate report")
        common_fields = {
            "channel",
            "gates",
            "generation",
            "run_id",
            "schema_version",
            "source_sha",
            "status",
            "version",
        }
        schema_version = report.get("schema_version")
        if (
            type(schema_version) is not int
            or schema_version != INSTALLER_PUBLICATION_SCHEMA_VERSION
        ):
            raise PublicationError("behavioral gate report is invalid")
        report_keys = set(report)
        is_nas_report = report_keys == common_fields | {"lanes", "tailscale_modes"}
        is_spark_report = report_keys == common_fields | {"lifecycle", "platform"}
        if not (is_nas_report or is_spark_report):
            raise PublicationError("behavioral gate report is invalid")
        if (
            report.get("status") != "passed"
            or report.get("channel") != arguments.channel
            or report.get("version") != arguments.version
            or report.get("source_sha") != identity["source_sha"]
            or report.get("generation") != identity["generation"]
            or report.get("run_id") != identity["run_id"]
            or (reused is not None and not is_spark_report)
        ):
            raise PublicationError(
                "behavioral gate report does not match the candidate"
            )
        gates = report.get("gates")
        if (
            not isinstance(gates, list)
            or not gates
            or gates != sorted(gates)
            or any(
                not isinstance(gate, str) or gate not in ACCEPTANCE_GATES
                for gate in gates
            )
            or len(gates) != len(set(gates))
            or observed.intersection(gates)
        ):
            raise PublicationError("behavioral gate report is invalid")
        if is_nas_report:
            lanes = report.get("lanes")
            tailscale_modes = report.get("tailscale_modes")
            if (
                lanes != sorted(NAS_ACCEPTANCE_LANES)
                or not isinstance(tailscale_modes, dict)
                or tailscale_modes
                != nas_acceptance_modes(test_mode=arguments.test_mode)
                or any(gate.startswith("spark_") for gate in gates)
            ):
                raise PublicationError("behavioral gate report is invalid")
        else:
            platform = report.get("platform")
            if (
                platform not in SPARK_GATES
                or gates != SPARK_GATES[platform]
                or platform in observed_spark_platforms
            ):
                raise PublicationError("Spark gate report provenance is invalid")
            try:
                validate_lifecycle(
                    report.get("lifecycle"),
                    platform=platform,
                    channel=arguments.channel,
                    version=arguments.version,
                    source_sha=identity["source_sha"],
                    generation=identity["generation"],
                    expected_publication_graph=identity["graphs"][platform],
                )
            except SparkContractError as error:
                raise PublicationError(
                    f"Spark gate report is invalid: {error}"
                ) from error
            observed_spark_platforms.add(platform)
        observed.update(gates)
    if observed != ACCEPTANCE_GATES or observed_spark_platforms != {"linux-arm64"}:
        raise PublicationError("behavioral acceptance gates are incomplete")

    receipt = {
        "channel": arguments.channel,
        "gates": dict.fromkeys(sorted(observed), True),
        "generation": arguments.generation,
        "issued_at": int(time.time()),
        "run_id": arguments.run_id,
        "schema_version": 2,
        "source_sha": arguments.source_sha,
        "status": "accepted",
        "version": arguments.version,
    }
    receipt_raw = _canonical(receipt)
    signature_raw = (_sign(arguments.signing_key, receipt_raw) + "\n").encode("ascii")
    for path in (arguments.output, arguments.signature_output):
        if path.exists() or path.is_symlink() or not path.parent.is_dir():
            raise PublicationError("acceptance output is unsafe")
    with tempfile.TemporaryDirectory(
        prefix=".installer-acceptance-", dir=arguments.output.parent
    ) as directory:
        temporary = Path(directory)
        receipt_path = temporary / "acceptance.json"
        signature_path = temporary / "acceptance.sig"
        _write(receipt_path, receipt_raw)
        _write(signature_path, signature_raw)
        os.link(receipt_path, arguments.output)
        try:
            os.link(signature_path, arguments.signature_output)
        except BaseException:
            arguments.output.unlink(missing_ok=True)
            raise
    print(f"sha256:{hashlib.sha256(receipt_raw).hexdigest()}")


def combine_nas_evidence(arguments: argparse.Namespace) -> None:
    if (
        VERSION.fullmatch(arguments.version) is None
        or SOURCE_SHA.fullmatch(arguments.source_sha) is None
        or SHA256.fullmatch(arguments.generation) is None
        or arguments.run_id <= 0
        or len(arguments.lane_report) != len(NAS_ACCEPTANCE_LANES)
        or (
            arguments.channel == "stable"
            and SEMVER.fullmatch(arguments.version) is None
        )
    ):
        raise PublicationError("NAS acceptance identity is invalid")

    lanes: set[str] = set()
    required_fields = {
        "channel",
        "gates",
        "generation",
        "lane",
        "run_id",
        "schema_version",
        "source_sha",
        "status",
        "tailscale_mode",
        "version",
    }
    for path in arguments.lane_report:
        report = _safe_json(path, "NAS acceptance lane report")
        if (
            set(report) != required_fields
            or type(report.get("schema_version")) is not int
            or report.get("schema_version") != 2
        ):
            raise PublicationError("NAS acceptance lane report is invalid")
        lane = report.get("lane")
        if (
            report.get("channel") != arguments.channel
            or report.get("generation") != arguments.generation
            or type(report.get("run_id")) is not int
            or report.get("run_id") != arguments.run_id
            or report.get("source_sha") != arguments.source_sha
            or report.get("status") != "passed"
            or report.get("version") != arguments.version
            or report.get("gates") != sorted(NAS_GATES)
            or not isinstance(lane, str)
            or lane not in NAS_ACCEPTANCE_LANES
            or lane in lanes
            or report.get("tailscale_mode")
            != nas_acceptance_modes(test_mode=arguments.test_mode).get(lane)
        ):
            raise PublicationError(
                "NAS acceptance lane report does not match the candidate"
            )
        lanes.add(lane)
    if lanes != NAS_ACCEPTANCE_LANES:
        raise PublicationError("NAS acceptance lanes are incomplete")

    output = arguments.output
    if (
        output.exists()
        or output.is_symlink()
        or output.parent.is_symlink()
        or not output.parent.is_dir()
    ):
        raise PublicationError("NAS acceptance output is unsafe")
    report = {
        "channel": arguments.channel,
        "gates": sorted(NAS_GATES),
        "generation": arguments.generation,
        "lanes": sorted(lanes),
        "run_id": arguments.run_id,
        "schema_version": INSTALLER_PUBLICATION_SCHEMA_VERSION,
        "source_sha": arguments.source_sha,
        "status": "passed",
        "tailscale_modes": nas_acceptance_modes(test_mode=arguments.test_mode),
        "version": arguments.version,
    }
    with tempfile.TemporaryDirectory(
        prefix=".nas-acceptance-", dir=output.parent
    ) as directory:
        temporary = Path(directory) / "report.json"
        _write(temporary, _canonical(report))
        os.link(temporary, output)
    print(f"sha256:{hashlib.sha256(_canonical(report)).hexdigest()}")


def _acceptance_object_bytes(
    filesystem: Path | None, remote: str | None, key: str
) -> bytes | None:
    if filesystem is not None:
        path = filesystem / key
        if not path.exists():
            return None
        return _safe_bytes(
            path, f"published acceptance object {key}", MAX_EVIDENCE_BYTES
        )
    assert remote is not None
    return _rclone_bytes(remote, key, MAX_EVIDENCE_BYTES)


def _reuse_existing_acceptance(
    plan: dict[str, Any],
    filesystem: Path | None,
    remote: str | None,
) -> bool:
    """Accept a completed replay of the same generation's signed evidence.

    Publication fan-in can trigger more than once for one source generation.
    Acceptance receipts intentionally remain immutable, so a later run may
    have a different run id and signature even though it proves the same
    generation.  Reuse the first complete, independently verifiable triplet;
    never overwrite it, and bound the wait if the first publisher is still
    uploading its three objects.
    """
    prefix = f"artifacts/{plan['channel']}/releases/{plan['generation']}/acceptance"
    keys = (
        f"{prefix}/receipt.json",
        f"{prefix}/receipt.sig",
        f"{prefix}/public-key.pem",
    )
    deadline = time.monotonic() + ACCEPTANCE_REPLAY_TIMEOUT
    while True:
        objects = tuple(
            _acceptance_object_bytes(filesystem, remote, key) for key in keys
        )
        present = tuple(content is not None for content in objects)
        if not any(present):
            return False
        if all(present):
            evidence_raw, signature_raw, public_key_raw = objects
            assert evidence_raw is not None
            assert signature_raw is not None
            assert public_key_raw is not None
            try:
                evidence = json.loads(evidence_raw)
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise PublicationError(
                    "published acceptance evidence is invalid"
                ) from error
            if not isinstance(evidence, dict) or evidence_raw != _canonical(evidence):
                raise PublicationError("published acceptance evidence is invalid")
            _validate_evidence(
                evidence,
                plan["channel"],
                plan["version"],
                plan["source_sha"],
                plan["generation"],
            )
            if not signature_raw.endswith(b"\n") or signature_raw.count(b"\n") != 1:
                raise PublicationError("published acceptance signature is invalid")
            try:
                signature = base64.b64decode(signature_raw.strip(), validate=True)
            except ValueError as error:
                raise PublicationError(
                    "published acceptance signature is invalid"
                ) from error
            if not signature:
                raise PublicationError("published acceptance signature is invalid")
            with tempfile.TemporaryDirectory(prefix=".installer-replay-") as directory:
                public_key_path = Path(directory) / "public-key.pem"
                public_key_path.write_bytes(public_key_raw)
                encoded = subprocess.run(
                    [
                        "openssl",
                        "pkey",
                        "-pubin",
                        "-in",
                        public_key_path,
                        "-outform",
                        "DER",
                    ],
                    cwd=ROOT,
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
                if encoded.returncode != 0:
                    raise PublicationError("published acceptance public key is invalid")
                public_key = _acceptance_public_key(
                    public_key_path,
                    hashlib.sha256(encoded.stdout).hexdigest(),
                )
            _verify_signature(
                public_key, evidence_raw, signature, "published acceptance evidence"
            )
            for key in keys:
                print(json.dumps({"key": key, "phase": "acceptance"}, sort_keys=True))
            return True
        if time.monotonic() >= deadline:
            raise PublicationError("published acceptance generation is incomplete")
        time.sleep(0.1)

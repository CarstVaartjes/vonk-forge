"""The Controller CA loads its signing key without modifying the secret."""

from datetime import timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from sqlalchemy.orm import sessionmaker

from vonk_agent_protocol.capability_reply import (
    CapabilityReason,
    ControllerCapability,
)
from vonk_control.capabilities import (
    CapabilityConfigurationError,
    CapabilityUnavailableError,
    RecoveringService,
)
from vonk_control.capability_contract import CapabilityAvailability
from vonk_control.pki.local_ca import LocalCertificateAuthority

from .ca_material import NOW, _csr, _write_material
from .test_local_ca import _binding


@pytest.mark.parametrize("encoding", ["canonical", "mismatch", "password"])
def test_key_encoding_signs_or_reports_typed_configuration_failure(
    tmp_path: Path, encoding: str
) -> None:
    """Catches accepting mismatches, rewriting the secret, or startup failure."""

    material = _write_material(tmp_path)
    key = material["intermediate_key"]
    if encoding == "mismatch":
        key = ed25519.Ed25519PrivateKey.generate()
    canonical = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b"test-ca-password"),
    )
    key_path, password_path = tmp_path / "intermediate-key", tmp_path / "password"
    key_path.write_bytes(canonical)
    password_path.write_bytes(
        b"wrong-password" if encoding == "password" else b"test-ca-password\n"
    )
    options = {
        "sessions": sessionmaker(),
        "root_certificate_path": material["root_path"],
        "intermediate_certificate_path": material["intermediate_path"],
        "intermediate_key_path": key_path,
        "password_path": password_path,
        "provisioner_name": "vonk-forge-agent",
        "provisioner_kid": material["kid"],
    }
    # Real loading/signing; PostgreSQL journal behavior lives in test_local_ca.
    if encoding == "password":
        with pytest.raises(
            CapabilityConfigurationError, match="rerun the NAS installer"
        ):
            LocalCertificateAuthority(**options)
        clock = NOW
        service = RecoveringService(
            ControllerCapability.CERTIFICATE_AUTHORITY,
            LocalCertificateAuthority,
            lambda: LocalCertificateAuthority(**options),
            lambda: clock,
        )
        with pytest.raises(CapabilityUnavailableError) as failure:
            service.require_service()
        assert (
            failure.value.reply.reason == CapabilityReason.CA_KEY_ENCODING_UNSUPPORTED
        )
        assert service.status.availability == CapabilityAvailability.UNAVAILABLE
        assert service.status.reason == CapabilityReason.CA_KEY_ENCODING_UNSUPPORTED
        assert key_path.read_bytes() == canonical
        # Simulate the operator fixing the secret. The normal capability
        # retry must recover without restarting or replacing Controller state.
        password_path.write_bytes(b"test-ca-password\n")
        clock += timedelta(seconds=61)
        ca = service.require_service()
        assert service.status.availability == CapabilityAvailability.AVAILABLE
    elif encoding == "mismatch":
        with pytest.raises(ValueError, match="does not match certificate"):
            LocalCertificateAuthority(**options)
        assert key_path.read_bytes() == canonical
        return
    else:
        ca = LocalCertificateAuthority(**options)
    csr = _csr()
    request = _binding(ca, csr)
    leaf = ca._certificate(request, x509.load_pem_x509_csr(csr))
    leaf.verify_directly_issued_by(material["intermediate"])
    assert str(leaf.serial_number) == request.serial
    assert leaf.not_valid_before_utc == NOW
    assert key_path.read_bytes() == canonical

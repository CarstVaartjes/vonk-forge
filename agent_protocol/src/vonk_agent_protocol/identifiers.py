"""Pattern-bound identifier strings the agent protocol and Controller share.

Each constrained id type is defined here once; contracts import it.
"""

from __future__ import annotations

from typing import Annotated, TypeGuard

from pydantic import StringConstraints

# The bare lowercase 64-hex SHA-256 body, without anchors, for patterns that
# embed a digest beside other tokens.
DIGEST_BODY_PATTERN = r"[0-9a-f]{64}"
PREFIXED_DIGEST_BODY_PATTERN = rf"sha256:{DIGEST_BODY_PATTERN}"
DIGEST_PATTERN = rf"^{DIGEST_BODY_PATTERN}$"
OCI_DIGEST_PATTERN = rf"^{PREFIXED_DIGEST_BODY_PATTERN}$"
NODE_PATTERN = r"^spk_[0-9a-f]{32}$"
# Any canonical-form UUID, whatever its version or variant nibbles.
UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
UUID4_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"

_DIGEST_CHARACTERS = frozenset("0123456789abcdef")


def is_digest(value: object) -> TypeGuard[str]:
    """Whether ``value`` is one bare lowercase 64-hex SHA-256 digest."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in _DIGEST_CHARACTERS for character in value)
    )


def is_prefixed_digest(value: object) -> TypeGuard[str]:
    """Whether ``value`` is ``sha256:`` followed by one bare SHA-256 digest."""
    return (
        isinstance(value, str) and value.startswith("sha256:") and is_digest(value[7:])
    )


Digest = Annotated[str, StringConstraints(pattern=DIGEST_PATTERN)]
PrefixedDigest = Annotated[str, StringConstraints(pattern=OCI_DIGEST_PATTERN)]
Sha256Digest = PrefixedDigest
OciDigest = PrefixedDigest
NodeId = Annotated[str, StringConstraints(pattern=NODE_PATTERN)]
UuidId = Annotated[str, StringConstraints(pattern=UUID_PATTERN)]
Uuid4Text = Annotated[str, StringConstraints(pattern=UUID4_PATTERN)]

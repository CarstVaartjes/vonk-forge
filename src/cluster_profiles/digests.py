"""Shared SHA-256 digest text checks for the vonkctl package."""

from __future__ import annotations

_DIGEST_CHARACTERS = frozenset("0123456789abcdef")


def is_sha256_digest(value: object) -> bool:
    """Whether ``value`` is one bare lowercase 64-hex SHA-256 digest."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in _DIGEST_CHARACTERS for character in value)
    )

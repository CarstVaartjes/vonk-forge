"""Default endpoint aliases from a recipe's served capabilities.

The Controller is the one owner of the default alias vocabulary.  A profile
assignment without an explicit ``--as`` (or name) takes the highest-priority
role the recipe serves, and a second eligible assignment in the same profile
gets ``<alias>-2``, then ``-3`` and so on.  ``code`` deliberately follows
``chat``: a recipe that serves both chat and code generation is named for its
primary chat role, while a code-only recipe is ``code``.

The alias words are stable names clients use, not display text and not the
recipe's title or slug.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

# Ordered from the most preferred default alias to the least preferred.  Each
# entry maps the capability names that justify the alias.  ``served_capabilities``
# comes from the signed catalog and may contain words a newer release adds;
# unknown words simply do not match a row.
_ROLE_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
    ("chat", frozenset({"chat", "text-generation"})),
    ("code", frozenset({"code-generation"})),
    (
        "vision",
        frozenset(
            {
                "image-understanding",
                "video-understanding",
                "audio-understanding",
                "ocr",
                "object-detection",
                "person-detection",
                "pose-estimation",
                "segmentation",
            }
        ),
    ),
    ("embeddings", frozenset({"embedding"})),
    (
        "image",
        frozenset(
            {
                "image-generation",
                "image-editing",
                "image-upscaling",
                "background-removal",
            }
        ),
    ),
    ("video", frozenset({"video-generation"})),
    (
        "speech",
        frozenset(
            {
                "audio-generation",
                "text-to-speech",
                "speech-recognition",
                "voice-cloning",
                "voice-design",
            }
        ),
    ),
    (
        "3d",
        frozenset(
            {
                "3d-generation",
                "material-estimation",
                "parametric-body-model",
                "motion-capture",
                "motion-generation",
                "retopology",
            }
        ),
    ),
    ("decision", frozenset({"decision"})),
)

# Recipe API modes are a narrower fallback when a revision carries no signed
# served_capabilities list.  Modes with no direct role keep themselves.
_MODE_ALIASES: Mapping[str, str] = {
    "chat": "chat",
    "decision": "decision",
    "audio_transcription": "transcription",
    "audio_speech": "speech",
    "embedding": "embeddings",
    "detection": "detection",
    "realtime": "realtime",
    "video_generation": "video",
    "image_generation": "image",
}


def default_alias_for_roles(
    capabilities: Iterable[str] | None, *, mode: str | None = None
) -> str | None:
    """The base default alias for a recipe's declared roles, without dedupe.

    Returns ``None`` when the revision declares neither a recognised capability
    nor a usable API mode; a caller then leaves an explicit name unset rather
    than inventing identity from title text.
    """

    if capabilities is not None:
        served = {str(item) for item in capabilities}
        for alias, words in _ROLE_GROUPS:
            if served & words:
                return alias
    if mode is not None:
        return _MODE_ALIASES.get(mode)
    return None


def suggest_assignment_alias(
    capabilities: Iterable[str] | None = None,
    taken: Iterable[str] = (),
    *,
    mode: str | None = None,
) -> str | None:
    """The next free default alias for a recipe, suffixing ``-2`` and up.

    ``taken`` is every alias already claimed in the profile (explicit names and
    earlier suggestions).  Comparison is case-insensitive; endpoint aliases
    are lowercase anyway.  An exhausted suffix is never silently dropped: the
    next free ordinal is returned.
    """

    base = default_alias_for_roles(capabilities, mode=mode)
    if base is None:
        return None
    occupied = {str(item).casefold() for item in taken if str(item)}
    if base.casefold() not in occupied:
        return base
    ordinal = 2
    while f"{base}-{ordinal}".casefold() in occupied:
        ordinal += 1
    return f"{base}-{ordinal}"


# Friendly aliases for callers that think in terms of a recipe's role rather
# than its capability list.
alias_for_roles = default_alias_for_roles
suggest_alias = suggest_assignment_alias

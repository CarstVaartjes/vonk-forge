"""Default endpoint aliases from a recipe's declared roles.

This mirrors the Controller's alias vocabulary for authoring-time suggestions;
the Controller still fills a missing alias on save, so an older client keeps
working.  ``tests/cluster_profiles/test_alias_suggestion.py`` compares both
owners so a new role or priority cannot drift between them.  Names are role
words, never recipe titles or slugs, and a repeated role takes ``-2``, ``-3``
and so on.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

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
    """The base alias for the highest-priority declared role, or ``None``."""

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
    """The next free alias in a profile for a recipe's declared roles."""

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


alias_for_roles = default_alias_for_roles
suggest_alias = suggest_assignment_alias

"""Web UI reads Controller lifecycle state sets from ``vocabulary.generated.ts``.

Kept because a hand-copied array or Set of lifecycle states in ``control/web/src``
keeps showing old groupings when the Controller adds or renames a state, and no
behaviour test catches a new literal copy (#3267).
"""

from __future__ import annotations

import re
from pathlib import Path

from vonk_agent_protocol.lifecycle_vocabulary import LifecycleState

ROOT = Path(__file__).resolve().parents[2]
WEB_SRC = ROOT / "control/web/src"

_LIFECYCLE_LITERALS = frozenset(
    {
        *(f'"{state.value}"' for state in LifecycleState),
        *(f"'{state.value}'" for state in LifecycleState),
        *(f"LifecycleState.{state.name}" for state in LifecycleState),
    }
)
_TOKEN = re.compile(
    r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|//[^\n]*|/\*.*?\*/',
    re.DOTALL,
)


def _strip_comments(source: str) -> str:
    """Replace // and /* */ comments with spaces while preserving string literals."""

    def _replace(match: re.Match[str]) -> str:
        text = match.group(0)
        if text[0] in {'"', "'"}:
            return text
        return "".join("\n" if ch == "\n" else " " for ch in text)

    return _TOKEN.sub(_replace, source)


def _split_top_level(body: str) -> list[str]:
    """Split an array literal body on top-level commas, respecting nesting and quotes."""
    parts: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    escaped = False
    for index, ch in enumerate(body):
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch in {quote, "\n"}:
                quote = None
            continue
        if ch in {'"', "'"}:
            quote = ch
        elif ch in {"[", "(", "{"}:
            depth += 1
        elif ch in {"]", ")", "}"}:
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(body[start:index].strip())
            start = index + 1
    tail = body[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def literal_lifecycle_state_sets(source: str) -> list[int]:
    """1-based line numbers of literal arrays/Sets carrying 2+ LifecycleState words."""
    cleaned = _strip_comments(source)
    stack: list[int] = []
    found: set[int] = set()
    quote: str | None = None
    escaped = False
    for index, ch in enumerate(cleaned):
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch in {quote, "\n"}:
                quote = None
            continue
        if ch in {'"', "'"}:
            quote = ch
        elif ch == "[":
            stack.append(index)
        elif ch == "]" and stack:
            open_index = stack.pop()
            elements = _split_top_level(cleaned[open_index + 1 : index])
            matches = sum(1 for item in elements if item in _LIFECYCLE_LITERALS)
            if matches >= 2:
                found.add(cleaned.count("\n", 0, open_index) + 1)
    return sorted(found)


def _is_checked_web_source(path: Path) -> bool:
    rel = path.relative_to(WEB_SRC)
    if rel.parts[0] == "test-fixtures":
        return False
    name = path.name
    return not name.endswith((".generated.ts", ".d.ts", ".test.ts", ".test.tsx"))


def test_web_has_no_hand_copied_lifecycle_state_sets() -> None:
    found = [
        f"{path.relative_to(WEB_SRC)}:{line}"
        for path in sorted(WEB_SRC.rglob("*"))
        if path.is_file()
        and path.suffix in {".ts", ".tsx"}
        and _is_checked_web_source(path)
        for line in literal_lifecycle_state_sets(path.read_text(encoding="utf-8"))
    ]
    assert found == [], (
        "Import lifecycle state sets from control/web/src/api/vocabulary.generated.ts "
        "instead of listing them by hand"
    )


def test_literal_lifecycle_state_set_guard_catches_sets_and_arrays() -> None:
    source = (
        'const URL = "https://vonkforge.ai";\n'
        "const ESC = `'${text.replace(/'/g, `'\\\\''`)}'`;\n"
        'const LIVE = new Set<string>(["queued", "running", LifecycleState.BACKOFF]);\n'
        'const OPS = [LifecycleState.FAILED, "succeeded"];\n'
        'const DESIRED = ["installed", "running"];\n'
        "const SINGLE = [LifecycleState.FAILED];\n"
        '// ["queued", "running"]\n'
    )
    assert literal_lifecycle_state_sets(source) == [3, 4]

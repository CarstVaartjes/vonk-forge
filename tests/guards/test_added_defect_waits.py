"""A newly added handler must not turn a TypeError/KeyError into a wait."""

from pathlib import Path

from tools.added_line_guards import defect_waits

_SOURCE = """\
def refused_retry(g):
    try:
        g()
    except (TypeError, ValueError) as error:
        raise RunSwitchRetryLater("x") from error


def classified_guard(g, is_definite):
    try:
        g()
    except KeyError as error:
        if is_definite(error):
            raise
        return _inspection_unavailable("x")


def classified_guard_with_and(g, is_definite):
    try:
        g()
    except KeyError as error:
        if not isinstance(error, ValueError) and is_definite(error):
            raise
        return _inspection_unavailable("x")


def wrapped(g):
    try:
        g()
    except TypeError as error:
        raise retry_later_unless_deterministic(
            RunSwitchCode.PLAN_UNAVAILABLE, error
        ) from error


def inspection_shape(g):
    try:
        g()
    except (OSError, TypeError):
        return _inspection_unavailable("x")


def mention_is_not_enough(g, is_definite):
    try:
        g()
    except KeyError as error:
        is_definite(error)
        return _inspection_unavailable("x")


def negated_is_not_enough(g, is_definite):
    try:
        g()
    except KeyError as error:
        if not is_definite(error):
            raise
        return _inspection_unavailable("x")


def guard_that_waits(g, is_definite):
    try:
        g()
    except KeyError as error:
        if is_definite(error):
            return _inspection_unavailable("x")


def guard_that_raises_a_wait(g, is_definite):
    try:
        g()
    except KeyError as error:
        if is_definite(error):
            raise RunSwitchRetryLater("x") from error


def guard_on_something_else(g, is_definite):
    try:
        g()
    except KeyError as error:
        if is_definite(TypeError()):
            raise
        return _inspection_unavailable("x")


def guard_with_or_true(g, is_definite):
    try:
        g()
    except KeyError as error:
        if is_definite(error) or True:
            raise
        return _inspection_unavailable("x")


def discarded_classifier(g):
    try:
        g()
    except KeyError as error:
        retry_later_unless_deterministic("x", error)
        return _inspection_unavailable("x")


def broad(g):
    try:
        g()
    except Exception:
        return RecipeRetryLater("x")
    try:
        g()
    except:
        return _inspection_unavailable("x")


def storage_fault_waits(g):
    try:
        g()
    except OSError as error:
        return _inspection_unavailable(str(error))


def parse_fallback(g):
    try:
        g()
    except (TypeError, ValueError):
        pass


def per_row_isolation(rows, g):
    for row in rows:
        try:
            g(row)
        except Exception:
            continue
    try:
        g()
    except KeyError:
        return None

"""
_HEADER = """\
diff --git a/control/src/vonk_control/run_switch_operations/x.py b/control/src/vonk_control/run_switch_operations/x.py
--- a/control/src/vonk_control/run_switch_operations/x.py
+++ b/control/src/vonk_control/run_switch_operations/x.py
"""


def _patch(first: int, last: int) -> str:
    count = last - first + 1
    lines = _SOURCE.splitlines()[first - 1 : last]
    return (
        _HEADER
        + f"@@ -0,0 +{first},{count} @@\n"
        + "".join(f"+{line}\n" for line in lines)
    )


def _flagged(tmp_path: Path, first: int = 1, last: int | None = None) -> list[int]:
    source = tmp_path / "control/src/vonk_control/run_switch_operations/x.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(_SOURCE)
    last = last or len(_SOURCE.splitlines())
    sites = defect_waits(_patch(first, last), tmp_path)
    return [int(site.rsplit(":", 1)[1]) for site in sites]


def _except(function: str, nth: int = 1) -> int:
    """The line of the ``nth`` ``except`` inside ``function``."""
    lines = _SOURCE.splitlines()
    start = lines.index(next(line for line in lines if f"def {function}(" in line))
    hits = [
        number
        for number, line in enumerate(lines[start:], start + 1)
        if line.lstrip().startswith("except")
    ]
    return hits[nth - 1]


def test_only_the_unclassified_waits_are_refused(tmp_path: Path) -> None:
    refused = [
        "refused_retry",
        "inspection_shape",
        "mention_is_not_enough",
        "negated_is_not_enough",
        "guard_that_waits",
        "guard_that_raises_a_wait",
        "guard_on_something_else",
        "guard_with_or_true",
        "discarded_classifier",
    ]
    expected = [_except(name) for name in refused]
    expected += [_except("broad", 1), _except("broad", 2)]
    assert _flagged(tmp_path) == sorted(expected)
    for clean in (
        "classified_guard",
        "classified_guard_with_and",
        "wrapped",
        "storage_fault_waits",
        "parse_fallback",
    ):
        assert _except(clean) not in _flagged(tmp_path)
    assert _except("per_row_isolation", 1) not in _flagged(tmp_path)
    assert _except("per_row_isolation", 2) not in _flagged(tmp_path)


def test_the_same_shape_outside_run_switch_operations_is_not_flagged(
    tmp_path: Path,
) -> None:
    source = tmp_path / "control/src/vonk_control/recipe_builds/x.py"
    source.parent.mkdir(parents=True)
    source.write_text(_SOURCE)
    patch = _patch(1, len(_SOURCE.splitlines())).replace(
        "run_switch_operations", "recipe_builds"
    )
    assert defect_waits(patch, tmp_path) == []

"""A newly added handler must not turn a TypeError/KeyError into a wait."""

from pathlib import Path

from tools.added_line_guards import defect_waits

_SOURCE = """\
def refused_retry(g):
    try:
        g()
    except (TypeError, ValueError) as error:
        raise RunSwitchRetryLater("x") from error


def classified(g, is_definite):
    try:
        g()
    except KeyError as error:
        if is_definite(error):
            raise
        return None


def wrapped(g):
    try:
        g()
    except TypeError as error:
        raise retry_later_unless_deterministic("x", error) from error


def returns_none(g):
    try:
        g()
    except KeyError:
        return None


def reservation_shape(g):
    try:
        r = g()
    except (KeyError, TypeError, ValueError, RuntimeError):
        r = None
    return r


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
        return None


def negated_is_not_enough(g, is_definite):
    try:
        g()
    except KeyError as error:
        if not is_definite(error):
            raise
        return None


def broad(g):
    try:
        g()
    except Exception:
        pass
    try:
        g()
    except:
        return None
    for item in g():
        try:
            g(item)
        except BaseException:
            continue


def other_retry_later(g):
    try:
        g()
    except TypeError as error:
        raise RecipeRetryLater("x") from error


def storage_fault_waits(g):
    try:
        g()
    except OSError as error:
        return _inspection_unavailable(str(error))


def old_handler_new_line(g):
    try:
        g()
    except KeyError:
        g()
        return None
"""
_HEADER = """\
diff --git a/control/src/vonk_control/x.py b/control/src/vonk_control/x.py
--- a/control/src/vonk_control/x.py
+++ b/control/src/vonk_control/x.py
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
    source = tmp_path / "control/src/vonk_control/x.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(_SOURCE)
    last = last or len(_SOURCE.splitlines())
    sites = defect_waits(_patch(first, last), tmp_path)
    return [int(site.rsplit(":", 1)[1]) for site in sites]


def _line(text: str, nth: int = 1) -> int:
    hits = [n for n, line in enumerate(_SOURCE.splitlines(), 1) if text in line]
    return hits[nth - 1]


def test_only_the_unclassified_handlers_are_refused(tmp_path: Path) -> None:
    flagged = _flagged(tmp_path)
    expected = [
        _line("except (TypeError, ValueError)"),
        _line("except KeyError:", 1),
        _line("except (KeyError, TypeError, ValueError, RuntimeError)"),
        _line("except (OSError, TypeError)"),
        _line("except KeyError as error:", 2),
        _line("except KeyError as error:", 3),
        _line("except Exception:"),
        _line("except:"),
        _line("except BaseException:"),
        _line("except TypeError as error:", 2),
        _line("except KeyError:", 2),
    ]
    assert flagged == sorted(expected)
    assert _line("except OSError") not in flagged
    assert _line("except TypeError as error:", 1) not in flagged


def test_a_handler_is_checked_when_only_a_body_line_is_added(tmp_path: Path) -> None:
    line = len(_SOURCE.splitlines())
    assert _flagged(tmp_path, line, line) == [_line("except KeyError:", 2)]

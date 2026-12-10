"""Recipe option validation and interactive choices."""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Mapping, Sequence

from cluster_profiles.cli_render.common import terminal_text
from cluster_profiles.cli_select import SelectorError
from cluster_profiles.control_client.common import typed
from cluster_profiles.control_client.errors import ControlMalformedResponse
from cluster_profiles.controller_cli.common import ControllerClient, _quoted
from cluster_profiles.controller_cli.selection import (
    _observe_selection,
    _selection_remaining,
)
from cluster_profiles.generated_control.models.recipe_detail_response import (
    RecipeDetailResponse,
)
from cluster_profiles.generated_control.models.recipe_revision_projection import (
    RecipeRevisionProjection,
)


def _option_target_index(names: Sequence[str], name: str | None) -> int:
    """The assignment ``--assignment NAME`` (or a profile's only one) names."""
    if name is None:
        if not names:
            raise ControlMalformedResponse("option assignment is not yet observed")
        if len(names) != 1:
            raise SelectorError(
                "profile configure --option needs --assignment NAME when the "
                "profile does not have exactly one assignment"
            )
        return 0
    matching = [
        index
        for index, named in enumerate(names)
        if named.casefold() == name.casefold()
    ]
    if not matching:
        raise ControlMalformedResponse("option assignment is not yet observed")
    if len(matching) != 1:
        raise SelectorError(f"ambiguous assignment named {name}")
    return matching[0]


def _configure_option_target(
    assignments: list[dict[str, object]], name: str | None
) -> dict[str, object]:
    names = [str(assignment.get("assignment_name", "")) for assignment in assignments]
    return assignments[_option_target_index(names, name)]


def _parse_option_flags(values: Sequence[str]) -> dict[str, str]:
    requested: dict[str, str] = {}
    for item in values:
        name, separator, value = item.partition("=")
        if not separator or not name or not value or name in requested:
            raise ValueError("--option requires unique NAME=VALUE values")
        requested[name] = value
    return requested


def _option_interactive(args: argparse.Namespace) -> bool:
    return (
        not (
            getattr(args, "global_json", False)
            or getattr(args, "json", False)
            or getattr(args, "no_input", False)
        )
        and sys.stdin.isatty()
        and sys.stderr.isatty()
    )


def _apply_option_choices(
    client: ControllerClient,
    assignment: dict[str, object],
    args: argparse.Namespace,
) -> None:
    """Save an explicit choice for every option the recipe declares.

    Precedence per option: ``--option``, the assignment's saved choice, an
    interactive answer, the recipe default. Nothing is ever required; with
    no ``--option`` and no terminal the Controller fills the defaults.
    """

    requested = _parse_option_flags(getattr(args, "option", []))
    saved = assignment.get("option_choices")
    chosen = dict(saved) if isinstance(saved, Mapping) else {}
    chosen.update(requested)
    if not _option_interactive(args):
        # The owner validates explicit choices against its current recipe.
        # Missing metadata never clears saved intent or substitutes defaults.
        if chosen:
            assignment["option_choices"] = chosen
        return
    selector = str(assignment["recipe_selector"])
    deadline = time.monotonic() + getattr(args, "timeout_seconds", 30)

    def recipe_options():
        detail = client.request(
            "GET",
            f"/api/recipe/{_quoted(selector)}",
            timeout_seconds=_selection_remaining(deadline),
            parse=RecipeDetailResponse.from_dict,
        )
        return typed(RecipeRevisionProjection.from_dict, detail.get("projected"))

    document = _observe_selection(recipe_options, deadline=deadline)
    options = document.options
    for option in options:
        name = option.name
        if name in chosen:
            continue
        default = next(
            choice.value for choice in option.choices if choice.default is True
        )
        chosen[name] = _prompt_option(option.to_dict(), default)
    if chosen:
        assignment["option_choices"] = chosen


def _prompt_option(option: Mapping[str, object], default: str) -> str:
    choices = [c for c in option["choices"] if isinstance(c, Mapping)]  # type: ignore[union-attr]
    values = [str(c["value"]) for c in choices]
    print(terminal_text(f"{option['label']}: {option['help']}"), file=sys.stderr)
    for choice in choices:
        marker = " (default)" if str(choice["value"]) == default else ""
        print(
            terminal_text(f"  {choice['value']}{marker}: {choice['label']}"),
            file=sys.stderr,
        )
        if choice.get("help"):
            print(terminal_text(f"    {choice['help']}"), file=sys.stderr)
    for _ in range(3):
        print(f"{option['name']} [{default}]: ", end="", file=sys.stderr, flush=True)
        answer = sys.stdin.readline(1024)
        if answer == "":
            return default
        answer = answer.strip()
        if not answer:
            return default
        if answer in values:
            return answer
        print(f"Valid values: {', '.join(values)}", file=sys.stderr)
    raise ValueError("option answer does not name a declared value")

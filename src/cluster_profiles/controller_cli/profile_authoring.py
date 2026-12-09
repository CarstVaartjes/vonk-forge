"""Profile draft authoring and assignment changes."""

from __future__ import annotations

import argparse
import copy
import time
from collections.abc import Callable, Mapping
from typing import cast

from cluster_profiles.cli_files import read_json_document, write_private_document
from cluster_profiles.cli_outcome import ObservationStatus
from cluster_profiles.cli_select import SelectorError
from cluster_profiles.control_client.common import checked, typed
from cluster_profiles.control_client.errors import (
    ControlClientError,
    ControlMalformedResponse,
)
from cluster_profiles.controller_cli.common import (
    ControllerClient,
    _known_http_refusal_status,
    _profile_number,
)
from cluster_profiles.controller_cli.observation import _bounded_timeout, _poll_path
from cluster_profiles.controller_cli.profile_options import (
    _apply_option_choices,
    _configure_option_target,
    _option_target_index,
)
from cluster_profiles.controller_cli.selection import (
    _read_concurrently,
    _resolve_recipe_selector,
    _resolve_spark_selectors,
    _selection_remaining,
    _skipped_read,
)
from cluster_profiles.generated_control.models.fleet_profile_definition import (
    FleetProfileDefinition,
)
from cluster_profiles.generated_control.models.fleet_profile_definition_view import (
    FleetProfileDefinitionView,
)
from cluster_profiles.generated_control.models.gpu_clock_policy import GpuClockPolicy


def _spark_id_list(value: object) -> list[str]:
    """The definition's bounded canonical decode already validated this field."""
    return cast(list[str], value)


def _with_assignment(
    definition,
    recipe_selector: str,
    spark_ids: list[str],
    args: argparse.Namespace,
    client: ControllerClient,
):
    """The definition with one recipe assignment added or widened.

    ``profile add`` saves the result; ``run`` reviews it first and saves it only
    after consent, so both build the same definition here.
    """
    assignments = definition.get("assignments", [])
    matching = [
        assignment
        for assignment in assignments
        if assignment["recipe_selector"] == recipe_selector
        and assignment.get("assignment_name") == args.assignment_name
    ]
    if len(matching) > 1:
        raise SelectorError("ambiguous assignment; select a unique assignment name")
    if matching:
        assignment = matching[0]
        assignment["spark_ids"] = sorted(
            set(_spark_id_list(assignment["spark_ids"])) | set(spark_ids)
        )
    else:
        assignment = {"recipe_selector": recipe_selector, "spark_ids": spark_ids}
        if args.assignment_name is not None:
            assignment["assignment_name"] = args.assignment_name
        assignments.append(assignment)
    _apply_option_choices(client, assignment, args)
    if args.model_variant is not None:
        assignment["model_variant"] = args.model_variant
    if args.desired_state is not None:
        assignment["desired_state"] = args.desired_state
    definition["assignments"] = assignments
    return definition


def _read_saved_definition(
    client: ControllerClient,
    args: argparse.Namespace,
    *,
    deadline: float | None = None,
    check: Callable[[FleetProfileDefinition], None] | None = None,
):
    """The saved definition view (revision and definition), readable or retried."""

    def readable_definition(observed: object) -> None:
        try:
            view = typed(FleetProfileDefinitionView.from_dict, observed)
            if view.definition is None:
                raise ControlMalformedResponse("saved profile has no definition")
            if check is not None:
                check(view.definition)
        except ControlClientError, TypeError, ValueError:
            raise ControlMalformedResponse(
                "saved profile definition is unavailable"
            ) from None

    return _poll_path(
        client,
        f"/api/profile/{_profile_number(args)}/definition",
        {},
        args,
        fetch_initial=True,
        terminal=lambda _: True,
        validate=readable_definition,
        deadline=deadline,
    )


def _profile_save(
    args: argparse.Namespace,
    client: ControllerClient,
    definition: Mapping[str, object],
    *,
    current_revision: int,
) -> dict[str, object]:
    expected = (
        args.expected_revision
        if args.expected_revision is not None
        else current_revision
    )
    body = {**definition, "expected_revision": expected}

    deadline = time.monotonic() + _bounded_timeout(args)
    try:
        result = client.request(
            "PUT",
            f"/api/profile/{_profile_number(args)}",
            body,
            timeout_seconds=_selection_remaining(deadline),
        )
    except (ControlClientError, OSError) as error:
        if isinstance(error, ControlClientError) and _known_http_refusal_status(
            error
        ) in {400, 401, 403, 409, 422}:
            # An intact owner answer is surfaced, including revision consent.
            raise

        def definition_view(observed: object) -> None:
            checked(FleetProfileDefinitionView.from_dict, observed)

        # There is no keyed PUT receipt route. Preserve the exact accepted
        # snapshot for observation; never overwrite a newer edit to reconcile.
        observed = _poll_path(
            client,
            f"/api/profile/{_profile_number(args)}/definition",
            {},
            args,
            fetch_initial=True,
            validate=definition_view,
            terminal=lambda _: False,
            deadline=deadline,
            attempts=3,
        )
        if args.observation.status == ObservationStatus.INTERRUPTED:
            return observed
        # A definition read cannot settle which PUT was accepted. Keep the
        # original typed owner/transport cause instead of a bare timed-out read.
        raise
    args.profile_saved = True
    return result


def _profile_authoring(
    args: argparse.Namespace, client: ControllerClient
) -> dict[str, object]:
    action = args.profile_action
    selection_deadline = (
        time.monotonic() + args.timeout_seconds if action in {"add", "remove"} else None
    )
    if action == "import":
        definition = read_json_document(args.file)
        if not isinstance(definition, dict):
            raise ValueError("profile definition must be a JSON object")
        return _profile_save(
            args, client, definition, current_revision=args.expected_revision
        )

    deadline = selection_deadline or (time.monotonic() + _bounded_timeout(args))

    def check(definition: FleetProfileDefinition) -> None:
        if action == "configure" and args.option:
            assignments = definition.assignments or []
            _option_target_index(
                [assignment.assignment_name or "" for assignment in assignments],
                args.assignment,
            )

    def read_definition():
        return _read_saved_definition(client, args, deadline=deadline, check=check)

    # The definition read and the selector resolutions only need `args`, so
    # they run at once, each with its own deadline and outcome. `remove` keeps
    # its recipe resolution sequential: it is needed only when the definition
    # has no assignment of that name (it uses the previous result).
    definition_outcome, recipe_outcome, spark_outcome = _read_concurrently(
        read_definition,
        (
            (
                lambda: _resolve_recipe_selector(
                    client, args.recipe_selector, deadline=selection_deadline
                )
            )
            if action == "add"
            else _skipped_read
        ),
        (
            (
                lambda: _resolve_spark_selectors(
                    client, list(args.spark), deadline=selection_deadline
                )
            )
            if selection_deadline is not None
            else _skipped_read
        ),
    )
    current = definition_outcome.get()
    if args.observation.status != "complete":
        return current
    current_revision = cast(int, current["revision"])
    definition = copy.deepcopy(
        checked(FleetProfileDefinition.from_dict, current["definition"])
    )
    if action == "export":
        if args.output is not None:
            write_private_document(args.output, definition)
            return {
                "profile": _profile_number(args),
                "revision": current_revision,
                "output": str(args.output),
            }
        args.document_output = True
        return definition
    assignments = cast(list[dict[str, object]], definition.get("assignments", []))
    if action == "configure":
        if (
            not any(
                value is not None
                for value in (
                    args.name,
                    args.description,
                    args.retention,
                    args.favorite,
                )
            )
            and not args.label
            and not args.remove_label
            and not args.option
            and args.gpu_clock is None
            and not args.clear_gpu_clock
        ):
            raise ValueError("profile configure requires at least one change")
        if args.gpu_clock is not None or args.clear_gpu_clock:
            target = _configure_option_target(assignments, args.assignment)
            if args.clear_gpu_clock:
                target.pop("gpu_clock", None)
            else:
                assert args.gpu_clock is not None
                parts = args.gpu_clock.split(",")
                if len(parts) != 2 or not all(
                    part.isascii() and part.isdigit() for part in parts
                ):
                    raise ValueError("--gpu-clock requires MIN,MAX in whole MHz")
                hard_max = cast(
                    int, GpuClockPolicy().hard_max_mhz
                )  # the policy constant
                if int(parts[1]) > hard_max:
                    # The hardware-safety edge is refused here as well as by
                    # the Controller and the agent: never send it.
                    raise ValueError(
                        f"GPU maximum exceeds {hard_max} MHz hardware-safety edge: "
                        "sustained load above the cap has hard-powered Sparks off"
                    )
                target["gpu_clock"] = {
                    "min_mhz": int(parts[0]),
                    "max_mhz": int(parts[1]),
                }
        if args.option:
            target = _configure_option_target(assignments, args.assignment)
            _apply_option_choices(client, target, args)
        if args.name is not None:
            definition["name"] = args.name
        if args.description is not None:
            definition["description"] = args.description
        if args.retention is not None:
            definition["installation_policy"] = args.retention
        if args.favorite is not None:
            definition["favorite"] = args.favorite == "true"
        labels = dict(cast(dict[str, str], definition.get("labels", {})))
        edits: dict[str, str] = {}
        for edit in args.label:
            key, separator, value = edit.partition("=")
            if not separator or not key or key in edits or key in args.remove_label:
                raise ValueError(
                    "label edits require unique KEY=VALUE values without conflicting removals"
                )
            edits[key] = value
        if len(set(args.remove_label)) != len(args.remove_label):
            raise ValueError("label removals must be unique")
        for key in args.remove_label:
            labels.pop(key, None)
        labels.update(edits)
        definition["labels"] = labels
    elif action == "add":
        definition = _with_assignment(
            definition,
            cast(str, recipe_outcome.get()),
            cast(list[str], spark_outcome.get()),
            args,
            client,
        )
    elif action == "remove":
        target = args.assignment.casefold()
        matching = [
            assignment
            for assignment in assignments
            if str(assignment.get("assignment_name", "")).casefold() == target
        ]
        if not matching:
            recipe = _resolve_recipe_selector(
                client, args.assignment, deadline=selection_deadline
            )
            matching = [
                assignment
                for assignment in assignments
                if assignment["recipe_selector"] == recipe
            ]
        spark_ids = cast(list[str], spark_outcome.get())
        if spark_ids:
            matching = [
                assignment
                for assignment in matching
                if set(spark_ids) <= set(_spark_id_list(assignment["spark_ids"]))
            ]
        if not matching:
            # The removal is already satisfied in this complete definition;
            # the owner still checks the requested revision on the save.
            return _profile_save(
                args, client, definition, current_revision=current_revision
            )
        if len(matching) != 1:
            raise SelectorError("assignment selector is ambiguous")
        removed = matching[0]
        remaining = (
            [
                spark
                for spark in _spark_id_list(removed["spark_ids"])
                if spark not in spark_ids
            ]
            if spark_ids
            else []
        )
        if remaining:
            removed["spark_ids"] = remaining
        else:
            assignments.remove(removed)
        definition["assignments"] = assignments
    if selection_deadline is not None:
        _selection_remaining(selection_deadline)
    return _profile_save(args, client, definition, current_revision=current_revision)

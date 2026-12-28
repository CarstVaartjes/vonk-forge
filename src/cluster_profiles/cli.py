"""Authenticated vonkctl adapter for the Controller API."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, NoReturn, cast, overload

from cluster_profiles.build_identity import current_build
from cluster_profiles.cli_artifact_jobs.client import _outcome_unknown
from cluster_profiles.cli_auth import AuthAction, run_auth
from cluster_profiles.cli_auth import render as render_auth
from cluster_profiles.cli_completion import completion_script
from cluster_profiles.cli_help import (
    GROUP_VIEWS,
    command_help,
    group_help,
    subcommands,
    usage_error,
)
from cluster_profiles.cli_json_contract import (
    CliErrorType,
    Reconcile,
    Word,
    failure_document,
    stamp_document,
)
from cluster_profiles.cli_outcome import (
    CommandOutcome,
    EnrollmentDeliveryError,
    Observation,
    ObservationStatus,
    Submission,
)
from cluster_profiles.cli_presentations import PRESENTATIONS
from cluster_profiles.cli_render.common import terminal_text
from cluster_profiles.cli_render.dispatch import render_payload
from cluster_profiles.cli_render.follow import FollowFeed
from cluster_profiles.cli_update import (
    CliInstallError,
    CliUpdateError,
    begin_interactive_update_check,
    cache_update_notice,
    configured_update_channel,
    interactive_notice,
    run_update,
)
from cluster_profiles.control_client.connection import resolve_credential
from cluster_profiles.control_client.errors import (
    _URL_CREDENTIALS,
    CommandInterrupted,
    ControlClientError,
    ControlNotConfigured,
    ControlSchemaRejected,
    ControlTransportError,
    ControlTransportUnsupported,
    ControlUnavailable,
    LocalInputError,
)
from cluster_profiles.control_client.transfers import ControlClient
from cluster_profiles.controller_cli.common import ControllerClient, NoLoadedProfile
from cluster_profiles.controller_cli.confirmation import ActionDeclined
from cluster_profiles.controller_cli.dispatch import run_controller
from cluster_profiles.controller_cli.parser import add_controller_commands
from cluster_profiles.error_reporting import NAMED_SECRET, ClientCode, scheme_value
from cluster_profiles.runtime_identity import packaged_runtime_identity

_MAX_TEXT_CHARS = 1_024
_BEARER = scheme_value("bearer")
_SENSITIVE_OPTION = re.compile(
    r"(?i)^--(?:[a-z0-9]+-)*"
    r"(?:authorization|api-key|credential(?:s)?|password|private-key|secret(?:-key)?|token)"
    r"(?:=|$)"
)


_UPDATE_ORIGIN = "https://install.vonkforge.ai"


class _UsageError(ValueError):
    def __init__(self, message: str, *, usage: str | None, next_step: str) -> None:
        super().__init__(message)
        self.usage = usage
        self.next_step = next_step


class _Subcommands(argparse._SubParsersAction):  # type: ignore[type-arg]
    """Subcommands whose own help opens with the summary their group lists."""

    def add_parser(self, name: str, **kwargs: Any) -> argparse.ArgumentParser:
        if "help" in kwargs:
            kwargs.setdefault("description", kwargs["help"])
        return super().add_parser(name, **kwargs)


class _CliParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.register("action", "parsers", _Subcommands)
        for action in self._actions:
            if isinstance(action, argparse._HelpAction):
                action.help = "Show help"

    def error(self, message: str) -> NoReturn:
        text, usage, next_step = usage_error(self, message)
        raise _UsageError(text, usage=usage, next_step=next_step)

    def format_help(self, formatter: argparse.HelpFormatter | None = None) -> str:
        del (
            formatter
        )  # 3.15 passes the formatter; help text is built by group_help/command_help
        if subcommands(self) is not None:
            return group_help(self)
        return command_help(self)


def _parser() -> argparse.ArgumentParser:
    parser = _CliParser(
        prog="vonkctl",
        description="Run models on your Spark fleet: see what runs where, "
        "prepare recipes, and load whole-fleet profiles.",
        epilog="Connection: run vonkctl auth login https://<controller>, "
        "then check it with vonkctl --check-connection.",
    )
    parser.add_argument(
        "--json",
        dest="global_json",
        action="store_true",
        help="Print one JSON document instead of text",
    )
    parser.add_argument(
        "--profile",
        dest="profile_number",
        type=int,
        default=None,
        metavar="N",
        help="Profile number; required to change a profile",
    )
    parser.add_argument(
        "--no-input",
        action="store_true",
        help="Never prompt; changes then need --yes",
    )
    parser.add_argument(
        "--check-connection",
        action="store_true",
        help="Check the Controller URL, token file, and access",
    )
    parser.add_argument(
        "--version", action="store_true", help="Show the installed version"
    )
    commands = parser.add_subparsers(
        dest="command", required=False, parser_class=_CliParser
    )
    add_controller_commands(commands)
    completion = commands.add_parser(
        "completion", help="Print shell completion for bash or zsh"
    )
    completion.add_argument(
        "shell", nargs="?", choices=("bash", "zsh"), metavar="SHELL", help="bash or zsh"
    )
    auth = commands.add_parser(
        "auth",
        help="Log in to the Controller, check the login, or forget it",
        description="The Controller login vonkctl keeps in ~/.config/vonkctl.",
    )
    auth_actions = auth.add_subparsers(dest="auth_action", parser_class=type(auth))
    login = auth_actions.add_parser(
        AuthAction.LOGIN.value,
        help="Ask for the admin password once and keep a 30-day token",
        description=(
            "Asks for the admin password (no echo), mints the Controller's CLI "
            "token, and stores only the token. The password is never stored."
        ),
    )
    login.add_argument(
        "url",
        nargs="?",
        metavar="URL",
        help="Controller address (default: the last login)",
    )
    login.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the password from stdin instead of asking (discouraged)",
    )
    status = auth_actions.add_parser(
        AuthAction.STATUS.value,
        help="Show the Controller, where the token comes from, its expiry",
    )
    logout = auth_actions.add_parser(
        AuthAction.LOGOUT.value,
        help="Revoke this login's token on the Controller and delete the local login",
    )
    tokens = auth_actions.add_parser(
        AuthAction.TOKENS.value,
        help="List the Controller's CLI tokens, or revoke one or all of them",
        description=(
            "Lists every CLI token (id, expiry, revoked, this login). --revoke ID "
            "revokes one at once, for example a lost laptop's; --revoke-all also "
            "ends every browser session and this login, so log in again after."
        ),
    )
    revocation = tokens.add_mutually_exclusive_group()
    revocation.add_argument(
        "--revoke", dest="token_id", metavar="ID", help="Revoke this CLI token"
    )
    revocation.add_argument(
        "--revoke-all",
        dest="revoke_all",
        action="store_true",
        help="Revoke every CLI token and browser session",
    )
    for auth_command in (login, status, logout, tokens):
        auth_command.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Print one JSON document instead of text",
        )
    update = commands.add_parser("update", help="Check for or install a newer vonkctl")
    update.add_argument(
        "--apply",
        action="store_true",
        help="Install the newer signed release in this Python environment",
    )
    update.add_argument(
        "--channel",
        choices=("dev", "stable"),
        default=None,
        help="Release channel (default: VONK_CLI_UPDATE_CHANNEL or stable)",
    )
    update.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Print one JSON document instead of text",
    )
    return parser


def _sanitize_text(
    value: object, *, limit: int | None = _MAX_TEXT_CHARS, terminal: bool = True
) -> str:
    text = str(value)
    text = _BEARER.sub("Bearer <redacted>", text)
    text = _URL_CREDENTIALS.sub(r"\1<redacted>@", text)
    text = NAMED_SECRET.sub(r"\1<redacted>", text)
    if "-----BEGIN " in text:
        text = text.split("-----BEGIN ", 1)[0] + "<redacted private key>"
    if limit is not None and len(text) > limit:
        text = text[: limit - 15] + "... (truncated)"
    return terminal_text(text) if terminal else text


@overload
def _sanitize(
    value: Mapping[str, object], *, terminal: bool = True
) -> dict[str, object]: ...


@overload
def _sanitize(value: object, *, terminal: bool = True) -> object: ...


def _sanitize(value: object, *, terminal: bool = True) -> object:
    if isinstance(value, str):
        return _sanitize_text(value, limit=None, terminal=terminal)
    if isinstance(value, Mapping):
        return {
            str(key): _sanitize(item, terminal=terminal) for key, item in value.items()
        }
    if isinstance(value, (tuple, list)):
        return [_sanitize(item, terminal=terminal) for item in value]
    return value


def _connected_origin() -> str | None:
    try:
        return resolve_credential().url
    except ControlClientError:
        return os.environ.get("VONK_CONTROL_URL")


def _arguments_may_contain_secrets(argv: Sequence[str]) -> bool:
    return any(
        _SENSITIVE_OPTION.match(argument.replace("_", "-"))
        or NAMED_SECRET.search(argument)
        or _BEARER.search(argument)
        or "-----BEGIN " in argument
        for argument in argv
    )


_LOCAL_FILE_ERRORS = (
    FileNotFoundError,
    PermissionError,
    IsADirectoryError,
    NotADirectoryError,
)


def _control_error(
    error: BaseException, args: argparse.Namespace | None = None
) -> dict[str, object]:
    unreadable = isinstance(error, _LOCAL_FILE_ERRORS) or (
        isinstance(error, OSError) and error.filename is not None
    )
    local = (
        unreadable
        or isinstance(error, LocalInputError)
        or (
            isinstance(error, (TypeError, ValueError))
            and not isinstance(error, ControlClientError)
        )
    )
    code = getattr(error, "code", None) or (
        ClientCode.LOCAL_IO_FAILED.value
        if unreadable
        else ClientCode.INTERNAL_ERROR.value
        if isinstance(error, TypeError)
        else ClientCode.INVALID_INPUT.value
        if local
        else ClientCode.CONTROL_API_ERROR.value
    )
    detail = getattr(error, "detail", str(error))
    if code == ClientCode.INTERNAL_ERROR:
        detail = f"internal vonkctl error: {type(error).__name__}: {error}"
    message = _plain_language_error(detail)
    message = (
        "control API unavailable"
        if isinstance(error, (ControlUnavailable, ControlTransportError, OSError))
        and not unreadable
        else message
    )
    result = dict(
        failure_document(
            message,
            CliErrorType.LOCAL if local else CliErrorType.CONTROL_API,
            code=code,
            detail=_sanitize_text(detail),
            recovery_actions=list(getattr(error, "recovery", ()) or ()),
            retryable=getattr(error, "retryable", False) is True,
            retry_time=getattr(error, "retry_time", None),
            retry_after_seconds=getattr(error, "retry_after_seconds", None),
            preserved=getattr(error, "preserved", None),
            required_bytes=getattr(error, "required_bytes", None),
            free_bytes=getattr(error, "free_bytes", None),
            shortfall_bytes=getattr(error, "shortfall_bytes", None),
            log_excerpt=getattr(error, "log_excerpt", None),
        )
    )
    observation = getattr(args, "observation", None)
    if (
        isinstance(observation, Observation)
        and observation.status == ObservationStatus.ENDED
        and not isinstance(error, (ControlNotConfigured, ControlTransportUnsupported))
    ):
        result.update(observation.document())
    candidates = getattr(error, "candidates", ())
    if candidates:
        result["candidates"] = list(candidates)
    context = getattr(error, "context", None)
    if context is not None:
        result.update(context.as_dict())
    submission = getattr(args, "submission", None) if args is not None else None
    if isinstance(submission, Submission):
        result["submission"] = submission.document()
        if submission.acceptance == "unknown":
            result["error"] = f"{submission.action.capitalize()} acceptance is unknown"
            cause = submission.failures[0] if submission.failures else {}
            status = cause.get("http_status")
            if (
                cause.get("stage") == "submit"
                and "detail" in cause
                and isinstance(status, int)
                and 400 <= status <= 499
            ):
                # The Controller's answer to the submit is the cause; a later
                # lookup miss must not replace it.
                for key in context.as_dict() if context is not None else ():
                    result.pop(key, None)
                result.update(
                    {key: value for key, value in cause.items() if key != "stage"}
                )
                result["detail"] = _sanitize_text(cause["detail"])
    if isinstance(submission, Submission):
        acceptance_may_exist = submission.acceptance in {"unknown", "accepted"}
    else:
        acceptance_may_exist = _outcome_unknown(error)
    result = {key: value for key, value in result.items() if value is not None}
    request_key = getattr(args, "request_key", None) if args is not None else None
    profile_load_not_submitted = (
        getattr(args, "command", None) == "run"
        or (
            getattr(args, "command", None) == "profile"
            and getattr(args, "profile_action", None) == "load"
        )
    ) and not isinstance(submission, Submission)
    if isinstance(request_key, str) and request_key and not profile_load_not_submitted:
        result["request_key"] = request_key
        noun = getattr(args, "command", None)
        fleet_upgrade_replay = None
        if (
            noun == "fleet"
            and getattr(args, "fleet_action", None) == "upgrade"
            and isinstance(submission, Submission)
            and submission.acceptance == "unknown"
        ):
            selector = getattr(args, "selector", None)
            scope = (
                ["--all"]
                if getattr(args, "all", False)
                else [selector]
                if isinstance(selector, str) and selector
                else []
            )
            if scope:
                fleet_upgrade_replay = shlex.join(
                    [
                        "vonkctl",
                        "fleet",
                        "upgrade",
                        *scope,
                        "--request-key",
                        request_key,
                        "--yes",
                    ]
                )
        if (
            noun in {"model", "recipe"}
            and getattr(args, f"{noun}_action", None) == "cancel"
        ):
            reconcile_operation = shlex.join(
                [
                    "vonkctl",
                    noun,
                    "cancel",
                    str(getattr(args, "operation_id", "")),
                    "--yes",
                    "--request-key",
                    request_key,
                    "--reason",
                    str(getattr(args, "reason", "operator requested cancellation")),
                ]
            )
        elif noun in {"model", "recipe"}:
            reconcile_operation = shlex.join(
                [
                    "vonkctl",
                    noun,
                    "progress",
                    "--request-key",
                    request_key,
                    "--follow",
                ]
            )
        elif noun in {"profile", "run"}:
            reconcile_operation = shlex.join(
                [
                    "vonkctl",
                    "--profile",
                    str(getattr(args, "profile_number", 1)),
                    "profile",
                    "progress",
                    "--request-key",
                    request_key,
                    "--follow",
                ]
            )
        elif fleet_upgrade_replay is not None:
            reconcile_operation = fleet_upgrade_replay
        else:
            reconcile_operation = "durable operation identity is unavailable"
        result["reconcile"] = {
            "operation": reconcile_operation,
            "request_key": request_key,
        }
    artifact_job_id = getattr(args, "artifact_job_id", None)
    if isinstance(artifact_job_id, str):
        result["artifact_job_id"] = artifact_job_id
    reconcile = getattr(args, "artifact_job_reconcile", None)
    if isinstance(reconcile, str):
        result["reconcile"] = {
            "operation": reconcile,
            **(
                {"request_key": request_key}
                if isinstance(request_key, str) and request_key
                else {}
            ),
        }
    uploaded = getattr(args, "artifact_job_uploaded", None)
    if isinstance(uploaded, list):
        result["uploaded_inputs"] = uploaded
    upload_unknown = getattr(args, "artifact_job_upload_unknown", None)
    if isinstance(upload_unknown, str):
        result["upload_acceptance"] = "unknown"
        result["input_name"] = upload_unknown
    downloaded = getattr(args, "artifact_job_downloaded", None)
    if isinstance(downloaded, list):
        result["downloaded_files"] = downloaded
        result["partial_collection"] = bool(downloaded)
        total_files = getattr(args, "artifact_job_download_total", None)
        if isinstance(total_files, int):
            result["downloaded_file_count"] = len(downloaded)
            result["expected_file_count"] = total_files
    if (
        getattr(args, "command", None) == Word.JOB
        and isinstance(request_key, str)
        and request_key
        and getattr(args, "job_action", None) == Word.CREATE
    ):
        result["reconcile"] = {
            "operation": shlex.join(
                [
                    "vonkctl",
                    "job",
                    "create",
                    "--run",
                    str(getattr(args, "run", "")),
                    "--file",
                    str(getattr(args, "file", "")),
                    "--request-key",
                    request_key,
                ]
            ),
            "request_key": request_key,
            **(
                {"artifact_job_id": artifact_job_id}
                if isinstance(artifact_job_id, str)
                else {}
            ),
        }
    artifact_job_command = getattr(args, "command", None) == Word.JOB
    artifact_job_action = (
        getattr(args, "job_action", None) if artifact_job_command else None
    )
    artifact_job_id = getattr(args, "artifact_job_id", None)
    artifact_reconcile = getattr(args, "artifact_job_reconcile", None)
    command_noun = getattr(args, "command", None)
    if artifact_job_command:
        if acceptance_may_exist:
            if isinstance(artifact_reconcile, str):
                result["reconcile"] = {
                    "operation": artifact_reconcile,
                    **(
                        {"request_key": request_key}
                        if isinstance(request_key, str)
                        and request_key
                        and artifact_job_action in {"submit", "cancel"}
                        else {}
                    ),
                }
        elif artifact_job_action in {"create", "upload", "submit", "cancel"}:
            if isinstance(artifact_job_id, str):
                result["reconcile"] = Reconcile(
                    operation=shlex.join(
                        ["vonkctl", Word.JOB, Word.DETAIL, artifact_job_id]
                    )
                )
            else:
                result.pop("reconcile", None)
    elif not acceptance_may_exist:
        result.pop("reconcile", None)
        if (
            isinstance(command_noun, str)
            and command_noun in {"model", "recipe"}
            and getattr(args, f"{command_noun}_action", None) == "cancel"
        ):
            operation_id = getattr(args, "operation_id", None)
            if isinstance(operation_id, str):
                result["reconcile"] = {
                    "operation": shlex.join(
                        [
                            "vonkctl",
                            command_noun,
                            "progress",
                            operation_id,
                            "--follow",
                        ]
                    )
                }
    return result


def _plain_language_error(detail: object) -> str:
    """Translate common operator refusals while retaining the wire detail."""
    return _sanitize_text(detail)


def _plain_language_document(value: object) -> object:
    """Preserve owner diagnostics while sanitizing terminal text."""
    if isinstance(value, Mapping):
        return {
            str(key): (
                _plain_language_error(item)
                if key == "detail" and isinstance(item, str)
                else _plain_language_document(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_plain_language_document(item) for item in value]
    return value


def _unfinished_job_line(result: object) -> str:
    """Say plainly that a watched job is still running when the watch ends.

    The per-Spark lines of a job carry their own states, so a finished Spark
    must never read as the job's outcome: the job is done only when its state
    is terminal, and a timed-out watch exits non-zero.
    """

    progress = result.get("progress") if isinstance(result, Mapping) else None
    if not isinstance(progress, Mapping):
        return ""
    done, total = progress.get("completed"), progress.get("total")
    if not isinstance(done, int) or not isinstance(total, int) or done >= total:
        return ""
    return f"\nThe job is still running: {done} / {total} done, not finished."


def _emit(
    payload: Mapping[str, object], args: argparse.Namespace, *, error: bool = False
) -> None:
    if getattr(args, "document_output", False):
        print(json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False))
        return
    json_output = args.global_json or getattr(args, "json", False)
    safe = _sanitize(payload, terminal=not json_output)
    if json_output:
        print(_json_text(stamp_document(args, safe, error=error)))
        return
    if error:
        if isinstance(safe.get("detail"), str):
            safe["detail"] = _plain_language_error(safe["detail"])
            if safe["detail"] == safe.get("error"):
                del safe["detail"]  # never print the same sentence twice
    else:
        safe = cast(dict[str, object], _plain_language_document(safe))
    preview = (
        getattr(args, "dry_run", False)
        or getattr(args, "outcome_context", None) == "preview"
    )
    preview_only = (
        not getattr(args, "dry_run", False)
        and getattr(args, "outcome_context", None) == "preview"
    )
    with redirect_stdout(sys.stderr if error or preview_only else sys.stdout):
        noun = getattr(args, "command", None) or "profile"
        if error and "observation" in safe:
            render_payload(
                {
                    key: value
                    for key, value in safe.items()
                    if key not in {"observation", "result"}
                },
                noun,
            )
        # ``auth`` is local: it has no Controller response presentation.
        PRESENTATIONS.get(
            (noun, getattr(args, f"{noun}_action", None)), render_payload
        )(
            safe,
            getattr(args, "command", None) or "profile",
            wide=getattr(args, "wide", False),
            action=(
                "connection"
                if getattr(args, "check_connection", False)
                else "preview"
                if preview
                else getattr(args, f"{getattr(args, 'command', '')}_action", None)
            ),
            technical=getattr(args, "technical", False),
            activity_filters=(
                {
                    "limit": getattr(args, "limit", 20),
                    "state": getattr(args, "state", None),
                    "target": getattr(args, "target", None),
                    "request_id": getattr(args, "request_id", None),
                }
                if getattr(args, "command", None) == "fleet"
                and getattr(args, "fleet_action", None) == "activity"
                else None
            ),
            artifact_job_action=(
                getattr(args, "job_action", None)
                if getattr(args, "command", None) == Word.JOB
                else None
            ),
        )


def _json_text(document: object) -> str:
    """One versioned JSON document: indented for a person, compact for a pipe."""

    if sys.stdout.isatty():
        return json.dumps(document, sort_keys=True, indent=2)
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


def _bare_group(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> argparse.ArgumentParser | None:
    """Return the group invoked without a command when it has no view of its own."""

    current = parser
    while (commands := subcommands(current)) is not None:
        chosen = getattr(args, commands.dest, None)
        if chosen is None:
            return None if current.prog in GROUP_VIEWS - {"vonkctl"} else current
        current = commands.choices[chosen]
    if current.prog == "vonkctl completion" and args.shell is None:
        return current
    return None


def main(
    argv: Sequence[str] | None = None,
    *,
    root: Path | None = None,
    control_client: object | None = None,
    request_id_factory: Callable[[], str] | None = None,
) -> int:
    """Run the API-backed CLI."""
    try:
        try:
            return _main(
                argv,
                root=root,
                control_client=control_client,
                request_id_factory=request_id_factory,
            )
        finally:
            # Argparse help exits early; its buffered output still belongs to
            # this process boundary rather than interpreter shutdown.
            sys.stdout.flush()
            sys.stderr.flush()
    except BrokenPipeError:
        # Avoid a second flush into the closed pipe during interpreter shutdown.
        for stream in (sys.stdout, sys.stderr):
            try:
                descriptor = stream.fileno()
            except AttributeError, OSError, ValueError:
                continue
            if descriptor not in (1, 2):
                continue
            null = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(null, descriptor)
            finally:
                os.close(null)
        return 141


def _report_usage_error(raw_argv: Sequence[str], error: _UsageError) -> int:
    error_args = argparse.Namespace(
        global_json="--json" in raw_argv, json=False, command="profile"
    )
    document = failure_document(
        "invalid command arguments"
        if _arguments_may_contain_secrets(raw_argv)
        else str(error),
        CliErrorType.ARGUMENTS,
        recovery_actions=[error.next_step],
    )
    if error.usage is not None:
        document["usage"] = error.usage
    _emit(document, error_args, error=True)
    return 2


def _main(
    argv: Sequence[str] | None = None,
    *,
    root: Path | None = None,
    control_client: object | None = None,
    request_id_factory: Callable[[], str] | None = None,
) -> int:
    del root
    raw_argv = tuple(argv) if argv is not None else tuple(sys.argv[1:])
    try:
        parser = _parser()
        args = parser.parse_args(raw_argv)
    except _UsageError as error:
        return _report_usage_error(raw_argv, error)

    if args.version:
        identity = current_build()
        identity["control_contract_sha256"] = (
            packaged_runtime_identity().control_contract_sha256
        )
        if args.global_json:
            print(_json_text(identity))
        else:
            source = identity["source_sha"] or "unstamped"
            print(f"vonkctl {identity['version']} ({source})")
        return 0
    if args.command == "completion" and args.shell is not None:
        print(completion_script(parser, args.shell), end="")
        return 0
    bare = _bare_group(parser, args)
    if bare is not None and not args.check_connection:
        if args.global_json:
            print(_json_text({"help": bare.format_help()}))
        else:
            bare.print_help()
        return 0
    if args.command == "update":
        try:
            result: dict[str, object] = run_update(
                channel=args.channel or configured_update_channel(),
                origin=_UPDATE_ORIGIN,
                apply=args.apply,
            )
            cache_update_notice(result)
            status = 0
        except (CliUpdateError, ControlClientError, OSError) as error:
            result = dict(failure_document(_sanitize_text(error), CliErrorType.UPDATE))
            if isinstance(error, CliInstallError):
                # Redact first: a cut line may lose the word that marks a secret.
                result["log_excerpt"] = _sanitize_text(
                    error.log_tail, limit=None, terminal=False
                )[-2000:]
            status = 2
        if args.global_json or getattr(args, "json", False):
            print(_json_text(stamp_document(args, result, error=status != 0)))
        else:
            for name, value in result.items():
                print(
                    f"{name.replace('_', ' ')}: {terminal_text(str(value))}",
                    file=sys.stderr if status else sys.stdout,
                )
        return status

    interactive = (
        sys.stderr.isatty()
        and sys.stdin.isatty()
        and not args.no_input
        and not args.global_json
        and not getattr(args, "json", False)
    )
    if interactive:
        begin_interactive_update_check()

    client: object = None
    with ExitStack() as resources:
        try:
            args.invocation = raw_argv
            if args.profile_number is not None and args.profile_number < 1:
                raise ValueError("--profile must be a positive stable profile number")
            if getattr(args, "requires_profile", False) and args.profile_number is None:
                return _report_usage_error(
                    raw_argv,
                    _UsageError(
                        "this command changes a profile, so it needs --profile N",
                        usage=None,
                        next_step=(
                            "add --profile N, for example: "
                            + (
                                "vonkctl " + shlex.join(["--profile", "1", *raw_argv])
                                if not _arguments_may_contain_secrets(raw_argv)
                                else "vonkctl --profile 1 ..."
                            )
                        ),
                    ),
                )
            if args.check_connection and args.command is not None:
                raise ValueError("--check-connection cannot be combined with a command")
            if args.command == "auth":
                auth_result = run_auth(
                    args.auth_action,
                    url=getattr(args, "url", None),
                    password_stdin=getattr(args, "password_stdin", False),
                    token_id=getattr(args, "token_id", None),
                    revoke_all=getattr(args, "revoke_all", False),
                )
                print(
                    _json_text(auth_result.document())
                    if args.global_json or getattr(args, "json", False)
                    else render_auth(auth_result)
                )
                return 2 if getattr(auth_result, "check_error", None) else 0
            client = (
                cast(ControllerClient, control_client)
                if control_client is not None
                else resources.enter_context(ControlClient.from_environment())
            )
            if args.check_connection:
                client.request("GET", "/api/fleet")
                _emit(
                    {
                        "connected": True,
                        "client": current_build(),
                        "authorized_read": "/api/fleet",
                        "origin": _connected_origin(),
                    },
                    args,
                )
                return 0
            last_progress: str | None = None
            feed = FollowFeed(
                sys.stderr,
                tty=sys.stderr.isatty() and not args.no_input,
                clean=_sanitize_text,
            )

            def render_watch(observed: Mapping[str, object]) -> None:
                nonlocal last_progress
                loginfo = getattr(args, "fleet_action", None) == "loginfo"
                if loginfo and not getattr(args, "follow", False):
                    return
                observation = getattr(args, "observation", None)
                note = (
                    f"Reconnecting: {observation.error}; last confirmed "
                    if isinstance(observation, Observation) and observation.error
                    else ""
                )
                if not (getattr(args, "watch", False) or loginfo):
                    feed.show(observed, note)
                    return
                buffer = StringIO()
                with redirect_stderr(buffer):
                    _emit(observed, args, error=True)
                message = note + buffer.getvalue().rstrip()
                if message != last_progress:
                    encoding = sys.stderr.encoding or "utf-8"
                    print(
                        message.encode(encoding, "backslashreplace").decode(encoding),
                        file=sys.stderr,
                    )
                    last_progress = message

            if not args.global_json and not getattr(args, "json", False):
                args._watch_callback = render_watch
            try:
                result = run_controller(
                    args,
                    client,
                    request_id_factory or (lambda: str(uuid.uuid4())),
                )
            finally:
                feed.close()
            outcome = CommandOutcome.from_command(args, result)
            if (
                outcome.observation
                and outcome.observation.status == "timed_out"
                and not (args.global_json or getattr(args, "json", False))
            ):
                print(
                    "Observation deadline reached."
                    + _unfinished_job_line(result)
                    + f"\nReconnect: {outcome.observation.reconnect_command}",
                    file=sys.stderr,
                )
                _emit(result, args)
            else:
                output = dict(outcome.output)
                submission = getattr(args, "submission", None)
                if (
                    outcome.observation
                    and outcome.observation.status in {"timed_out", "interrupted"}
                    and isinstance(submission, Submission)
                ):
                    output["submission"] = submission.document()
                    output["request_key"] = submission.request_key
                _emit(output, args)
            if getattr(args, "profile_saved", False) and not (
                args.global_json or getattr(args, "json", False)
            ):
                print("Saved; running fleet unchanged.")
            if interactive:
                notice = interactive_notice()
                if notice:
                    print(notice, file=sys.stderr)
            return outcome.exit_code
        except BrokenPipeError:
            raise
        except ActionDeclined as error:
            _emit(
                failure_document(
                    str(error),
                    CliErrorType.DECLINED,
                    recovery_actions=list(error.next_steps),
                ),
                args,
                error=True,
            )
            return 2
        except NoLoadedProfile as error:
            return _report_usage_error(
                raw_argv,
                _UsageError(str(error), usage=None, next_step="vonkctl profile list"),
            )
        except EnrollmentDeliveryError as error:
            _emit(error.document, args, error=True)
            return 130 if error.interrupted else 2
        except (
            ControlClientError,
            OSError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
        ) as error:
            if isinstance(error, ControlSchemaRejected) and isinstance(
                client, ControlClient
            ):
                # A read outside ``request`` still names a Controller on another
                # contract, once its own re-reads ended.
                error = client.contract_mismatch_or(error)
            _emit(_control_error(error, args), args, error=True)
            return 2
        except KeyboardInterrupt:
            observation = getattr(args, "observation", None)
            if isinstance(observation, Observation):
                observation.status = ObservationStatus.INTERRUPTED
                _emit(observation.document(), args, error=True)
                return 130
            _emit(
                _control_error(CommandInterrupted(), args),
                args,
                error=True,
            )
            return 130

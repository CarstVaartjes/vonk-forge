"""Fail-closed static policy for recipe Dockerfiles and Compose documents."""

from __future__ import annotations

import json
import re
import shlex
import urllib.parse
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

import yaml

from vonk_agent_protocol.reason_codes.sources import SourceBundleCode, SourcePolicyCode
from vonk_control.source_bundles import GeneratedSourceBundle

_PINNED_IMAGE = re.compile(r"^[^\s$]+@sha256:([0-9a-f]{64})$")
_NON_ROOT_USER = re.compile(r"^[1-9][0-9]*(?::[1-9][0-9]*)?$")
_COMPOSE_NAMES = frozenset(
    {"compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml"}
)
_HEREDOC_KEYWORDS = frozenset({"RUN", "COPY", "ADD"})
_HEREDOC_END = re.compile(r"(-?)\s*(['\"]?)([\w\\.-][^\s'\"<>|&;()]*)")
_CONTINUATION = re.compile(r"\\[ \t]*\Z")
# The white space that may stand before a comment: Go's ``unicode.IsSpace``.
# ``str.strip()`` alone also drops the four separators U+001C to U+001F.
_BLANKS = "".join(
    character
    for character in map(chr, range(0x3001))
    if character.isspace() and not "\x1c" <= character <= "\x1f"
)
_ESCAPE_DIRECTIVE = re.compile(
    r"^\ufeff?\s*#\s*escape\s*=", re.IGNORECASE | re.MULTILINE
)
_HTTPS_URL = re.compile(r"https://[^\s\"'<>]+")


@dataclass(frozen=True, slots=True)
class SourcePolicyFinding:
    code: str
    path: str
    line: int | None
    detail: str


@dataclass(frozen=True, slots=True)
class SourcePolicyReport:
    passed: bool
    source_bundle_sha256: str
    dockerfile: str
    findings: tuple[SourcePolicyFinding, ...]

    def describe(self) -> str:
        """Every finding as ``code path[:line] detail``, for CI and operators."""

        return "; ".join(
            f"{finding.code} {finding.path}"
            f"{'' if finding.line is None else f':{finding.line}'}: {finding.detail}"
            for finding in self.findings
        )


class SourcePolicyError(ValueError):
    def __init__(self, report: SourcePolicyReport) -> None:
        self.report = report
        super().__init__(
            report.findings[0].detail if report.findings else "source policy failed"
        )


def inspect_build_source_policy(
    recipe: Mapping[str, object], bundle: GeneratedSourceBundle
) -> SourcePolicyReport:
    findings: list[SourcePolicyFinding] = []
    build = recipe.get("build")
    context = build.get("context") if isinstance(build, Mapping) else None
    dockerfile = build.get("dockerfile") if isinstance(build, Mapping) else None
    dockerfile_path = dockerfile if isinstance(dockerfile, str) else "Dockerfile"
    network = build.get("network") if isinstance(build, Mapping) else None
    # An empty host list builds offline; otherwise only these hosts are public.
    allowed_hosts = (
        frozenset(
            host.lower() for host in network.get("hosts", ()) if isinstance(host, str)
        )
        if isinstance(network, Mapping)
        else frozenset()
    )
    expected = context.get("sha256") if isinstance(context, Mapping) else None
    if expected != bundle.sha256:
        findings.append(
            SourcePolicyFinding(
                SourceBundleCode.DIGEST_MISMATCH_,
                dockerfile_path,
                None,
                "recipe source digest does not match the canonical bundle",
            )
        )
    payload = bundle.files.get(dockerfile_path)
    if payload is None:
        findings.append(
            SourcePolicyFinding(
                SourcePolicyCode.MISSING,
                dockerfile_path,
                None,
                "recipe Dockerfile is missing from the source bundle",
            )
        )
    else:
        findings.extend(
            _inspect_dockerfile(
                dockerfile_path,
                payload,
                allowed_hosts=allowed_hosts,
            )
        )
    for path, content in bundle.files.items():
        if PurePosixPath(path).name.lower() in _COMPOSE_NAMES:
            findings.extend(_inspect_compose(path, content))
    ordered = tuple(
        sorted(findings, key=lambda item: (item.path, item.line or 0, item.code))
    )
    return SourcePolicyReport(not ordered, bundle.sha256, dockerfile_path, ordered)


def enforce_build_source_policy(
    recipe: Mapping[str, object], bundle: GeneratedSourceBundle
) -> SourcePolicyReport:
    report = inspect_build_source_policy(recipe, bundle)
    if not report.passed:
        raise SourcePolicyError(report)
    return report


def _from_images(text: str) -> Iterator[tuple[str, str]]:
    """Every ``FROM`` as (image, platform); the platform defaults to linux/arm64."""

    for _line, keyword, argument in _dockerfile_instructions(text):
        if keyword == "FROM":
            platform = "linux/arm64"
            image = ""
            for token in argument.split():
                if not token.startswith("--platform="):
                    image = token
                    break
                platform = token.removeprefix("--platform=")
            yield image, platform


def dockerfile_build_inputs(payload: bytes) -> list[dict[str, str]]:
    """The unique pinned images a Dockerfile builds on, as a package names them."""

    inputs: list[dict[str, str]] = []
    for reference, platform in _from_images(payload.decode("utf-8")):
        if reference == "scratch":
            continue
        if "@sha256:" not in reference:
            raise ValueError("every Dockerfile FROM must pin a digest")
        item = {"kind": "oci-image", "reference": reference, "platform": platform}
        if item not in inputs:
            inputs.append(item)
    if not inputs:
        raise ValueError("Dockerfile has no FROM image")
    return inputs


def dockerfile_base_images(payload: bytes) -> tuple[dict[str, str], ...]:
    """Return the ordered, unique immutable FROM authorities in a checked file."""

    text = payload.decode("utf-8")
    images: list[dict[str, str]] = []
    seen: set[str] = set()
    for reference, _platform in _from_images(text):
        if reference == "scratch" or reference in seen:
            continue
        matched = _PINNED_IMAGE.fullmatch(reference)
        if matched is None:
            raise ValueError("Dockerfile base image authority is invalid")
        images.append(
            {
                "manifest_digest": f"sha256:{matched.group(1)}",
                "reference": reference,
            }
        )
        seen.add(reference)
    return tuple(images)


def _inspect_dockerfile(
    path: str,
    payload: bytes,
    *,
    allowed_hosts: frozenset[str],
) -> list[SourcePolicyFinding]:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return [
            _finding(
                SourcePolicyCode.INVALID_UTF8, path, None, "Dockerfile must be UTF-8"
            )
        ]
    if _ESCAPE_DIRECTIVE.search(text):
        return [
            _finding(
                SourcePolicyCode.FROM_MISSING,
                path,
                None,
                "an escape directive changes where instructions end, so the base "
                "images cannot be reviewed; remove it",
            )
        ]
    findings: list[SourcePolicyFinding] = []
    aliases: set[str] = set()
    final_user: tuple[str, int] | None = None
    saw_from = False
    for line_number, upper, argument in _dockerfile_instructions(text):
        if upper in _HEREDOC_KEYWORDS and any(_heredocs(argument)):
            findings.append(
                _finding(
                    SourcePolicyCode.HEREDOC_FORBIDDEN,
                    path,
                    line_number,
                    "Dockerfile heredocs are not accepted",
                )
            )
        if upper == "FROM":
            saw_from = True
            final_user = None
            tokens = argument.split()
            tokens = [token for token in tokens if not token.startswith("--platform=")]
            base = tokens[0] if tokens else ""
            pinned = _PINNED_IMAGE.fullmatch(base)
            if pinned is not None and pinned.group(1) == "0" * 64:
                findings.append(
                    _finding(
                        SourcePolicyCode.BASE_PLACEHOLDER,
                        path,
                        line_number,
                        "replace the all-zero base-image placeholder with a verified linux/arm64 digest",
                    )
                )
            elif base != "scratch" and pinned is None:
                findings.append(
                    _finding(
                        SourcePolicyCode.BASE_UNPINNED,
                        path,
                        line_number,
                        "every base image must be pinned by sha256 digest",
                    )
                )
            if len(tokens) >= 3 and tokens[-2].lower() == "as":
                aliases.add(tokens[-1])
        elif upper == "USER":
            final_user = (argument.strip(), line_number)
        elif upper == "ADD":
            findings.append(
                _finding(
                    SourcePolicyCode.ADD_FORBIDDEN,
                    path,
                    line_number,
                    "ADD is forbidden; use bounded local COPY",
                )
            )
        elif upper == "ONBUILD":
            findings.append(
                _finding(
                    SourcePolicyCode.ONBUILD_FORBIDDEN,
                    path,
                    line_number,
                    "ONBUILD may hide deferred build instructions",
                )
            )
        elif upper == "RUN":
            lowered = argument.lower()
            for url in _HTTPS_URL.findall(argument):
                host = urllib.parse.urlsplit(url).hostname
                if host is None or host.lower() not in allowed_hosts:
                    findings.append(
                        _finding(
                            SourcePolicyCode.NETWORK_HOST,
                            path,
                            line_number,
                            "Dockerfile URL host is outside the declared build allowlist",
                        )
                    )
            if re.search(r"--mount\s*=\s*type\s*=\s*(?:secret|ssh)", lowered):
                findings.append(
                    _finding(
                        SourcePolicyCode.SECRET_MOUNT,
                        path,
                        line_number,
                        "secret and SSH build mounts are forbidden",
                    )
                )
            if "--network=host" in lowered or "--security=insecure" in lowered:
                findings.append(
                    _finding(
                        SourcePolicyCode.BUILD_PRIVILEGE,
                        path,
                        line_number,
                        "host networking and insecure build execution are forbidden",
                    )
                )
        elif upper == "COPY":
            findings.extend(_inspect_copy(path, line_number, argument, aliases))
    if not saw_from:
        findings.append(
            _finding(
                SourcePolicyCode.FROM_MISSING,
                path,
                None,
                "Dockerfile must declare a base stage",
            )
        )
    if final_user is None or _NON_ROOT_USER.fullmatch(final_user[0]) is None:
        findings.append(
            _finding(
                SourcePolicyCode.ROOT_USER,
                path,
                final_user[1] if final_user else None,
                "the final image stage must select an explicit numeric non-root user",
            )
        )
    return findings


def _heredocs(argument: str) -> Iterator[tuple[str, bool]]:
    """The end word of each BuildKit heredoc a RUN/COPY/ADD argument starts, and
    whether tabs before it are stripped (``<<-``).

    BuildKit lexes the line into words and treats a word matching
    ``^\\d*<<-?[^<]*$`` as a heredoc start, so ``<<<`` here-strings are not
    heredocs and ``RUN cat <<<"x"`` is accepted.  We scan with quote awareness
    instead: ``<<`` inside single or double quotes (awk, sed or grep patterns,
    exec-form JSON strings) is data, and so is ``<<`` inside ``((...))``
    arithmetic.  Outside quotes, ``<<`` followed by an optional ``-``,
    optional blanks, an optional quote and a word character is a heredoc,
    including the no-space form ``cat<<EOF`` that the shell itself would honour.
    """
    quote = ""
    arith = 0
    i, n = 0, len(argument)
    while i < n:
        char = argument[i]
        if quote:
            if char == "\\" and quote == '"':
                i += 2
                continue
            if char == quote:
                quote = ""
        elif char == "\\":
            i += 2
            continue
        elif char in "'\"":
            quote = char
        elif argument.startswith("((", i):
            arith += 1
            i += 2
            continue
        elif argument.startswith("))", i) and arith:
            arith -= 1
            i += 2
            continue
        elif char == "<" and not arith and argument.startswith("<<", i):
            if argument.startswith("<<<", i):
                i += 3
                continue
            if word := _HEREDOC_END.match(argument, i + 2):
                yield word[3].replace("\\", ""), bool(word[1])
                i = word.end() + len(word[2])
            else:
                i += 2
            continue
        i += 1


def _dockerfile_instructions(text: str) -> Iterator[tuple[int, str, str]]:
    """Every instruction as (first line, upper-case keyword, joined argument).

    The one reader of Dockerfiles. It splits and joins lines exactly as the
    parser of the Spark builder (Podman) does, because a line read differently
    can hide a ``FROM``. Comment and empty lines inside a continuation are
    dropped, and a heredoc body is data, so a Python ``from x import y`` inside
    a ``RUN`` is never a ``FROM``.
    """

    lines = [
        line.removesuffix("\r") for line in text.removeprefix("\ufeff").split("\n")
    ]
    index = 0
    while index < len(lines):
        start = index + 1
        logical = ""
        continues = False
        while index < len(lines):
            line = lines[index]
            index += 1
            content = line.lstrip(_BLANKS)
            if content and not content.startswith("#"):
                logical += _CONTINUATION.sub("", line)
                continues = _CONTINUATION.search(line) is not None
            if not continues:
                break
        words = logical.split(maxsplit=1)
        if not words:
            continue
        keyword = words[0].upper()
        argument = words[1].rstrip() if len(words) > 1 else ""
        yield start, keyword, argument
        if keyword in _HEREDOC_KEYWORDS:
            index = _heredoc_body_end(lines, index, argument)


def _heredoc_body_end(lines: list[str], start: int, argument: str) -> int:
    """The index after the heredoc bodies ``argument`` opens.

    It is ``start`` when it opens none, or when a body has no end line.
    """

    at = start
    for end, strips_tabs in _heredocs(argument):
        for index in range(at, len(lines)):
            line = lines[index].rstrip("\r")
            if (line.lstrip("\t") if strips_tabs else line) == end:
                at = index + 1
                break
        else:
            return start
    return at


def _inspect_copy(
    path: str, line: int, argument: str, aliases: set[str]
) -> list[SourcePolicyFinding]:
    findings: list[SourcePolicyFinding] = []
    try:
        tokens = (
            json.loads(argument)
            if argument.lstrip().startswith("[")
            else shlex.split(argument)
        )
    except json.JSONDecodeError, ValueError:
        return [
            _finding(
                SourcePolicyCode.COPY_INVALID,
                path,
                line,
                "COPY syntax cannot be reviewed safely",
            )
        ]
    if not isinstance(tokens, list) or not all(
        isinstance(token, str) for token in tokens
    ):
        return [
            _finding(
                SourcePolicyCode.COPY_INVALID,
                path,
                line,
                "COPY syntax cannot be reviewed safely",
            )
        ]
    sources: list[str] = []
    copies_from_stage = False
    for token in tokens:
        if token.startswith("--from="):
            copies_from_stage = True
            source = token.removeprefix("--from=")
            pinned = _PINNED_IMAGE.fullmatch(source)
            if pinned is not None and pinned.group(1) == "0" * 64:
                findings.append(
                    _finding(
                        SourcePolicyCode.COPY_BASE_PLACEHOLDER,
                        path,
                        line,
                        "replace the all-zero external COPY placeholder with a verified digest",
                    )
                )
            elif source not in aliases and pinned is None:
                findings.append(
                    _finding(
                        SourcePolicyCode.COPY_BASE_UNPINNED,
                        path,
                        line,
                        "external COPY stage must be digest-pinned",
                    )
                )
        elif not token.startswith("--"):
            sources.append(token)
    for source in sources[:-1]:
        source_path = PurePosixPath(source)
        if (
            (source.startswith("/") and not copies_from_stage)
            or source.startswith("~")
            or ".." in source_path.parts
            or "$" in source
        ):
            findings.append(
                _finding(
                    SourcePolicyCode.COPY_PATH,
                    path,
                    line,
                    "COPY source must stay within the canonical context",
                )
            )
    return findings


def _inspect_compose(path: str, payload: bytes) -> list[SourcePolicyFinding]:
    if len(payload) > 256 * 1024:
        return [
            _finding(
                SourcePolicyCode.TOO_LARGE,
                path,
                None,
                "Compose policy input exceeds 256 KiB",
            )
        ]
    try:
        document = yaml.safe_load(payload.decode("utf-8"))
    except UnicodeDecodeError, yaml.YAMLError:
        return [
            _finding(
                SourcePolicyCode.INVALID,
                path,
                None,
                "Compose document is not valid UTF-8 YAML",
            )
        ]
    if not isinstance(document, Mapping) or not isinstance(
        document.get("services"), Mapping
    ):
        return [
            _finding(
                SourcePolicyCode.INVALID,
                path,
                None,
                "Compose document must contain a services mapping",
            )
        ]
    findings: list[SourcePolicyFinding] = []
    for service_name, raw_service in document["services"].items():
        service_path = f"{path}:services.{service_name}"
        if not isinstance(raw_service, Mapping):
            findings.append(
                _finding(
                    SourcePolicyCode.SERVICE_INVALID,
                    service_path,
                    None,
                    "Compose service must be a mapping",
                )
            )
            continue
        if raw_service.get("privileged") is True:
            findings.append(
                _finding(
                    SourcePolicyCode.PRIVILEGED,
                    service_path,
                    None,
                    "privileged Compose services are forbidden",
                )
            )
        findings.extend(
            _finding(
                SourcePolicyCode.HOST_NAMESPACE,
                service_path,
                None,
                f"host {key} is forbidden",
            )
            for key in ("network_mode", "pid", "ipc", "uts", "userns_mode")
            if raw_service.get(key) == "host"
        )
        if raw_service.get("cap_add"):
            findings.append(
                _finding(
                    SourcePolicyCode.CAPABILITIES,
                    service_path,
                    None,
                    "added Linux capabilities are forbidden",
                )
            )
        if raw_service.get("devices"):
            findings.append(
                _finding(
                    SourcePolicyCode.DEVICES,
                    service_path,
                    None,
                    "Compose device passthrough is not a build input",
                )
            )
        options = raw_service.get("security_opt", [])
        if isinstance(options, str):
            options = [options]
        if isinstance(options, list) and any(
            "unconfined" in str(item).lower() for item in options
        ):
            findings.append(
                _finding(
                    SourcePolicyCode.UNCONFINED,
                    service_path,
                    None,
                    "unconfined security profiles are forbidden",
                )
            )
        findings.extend(
            _inspect_compose_volumes(service_path, raw_service.get("volumes", []))
        )
    return findings


def _inspect_compose_volumes(path: str, volumes: object) -> list[SourcePolicyFinding]:
    if not isinstance(volumes, list):
        return [
            _finding(
                SourcePolicyCode.VOLUMES_INVALID,
                path,
                None,
                "Compose volumes must be a list",
            )
        ]
    findings: list[SourcePolicyFinding] = []
    for volume in volumes:
        if isinstance(volume, str):
            source = volume.split(":", 1)[0]
            host_bind = source.startswith(("/", ".", "~"))
            socket = "docker.sock" in volume or "podman.sock" in volume
        elif isinstance(volume, Mapping):
            source = str(volume.get("source", ""))
            host_bind = volume.get("type") == "bind" or source.startswith(
                ("/", ".", "~")
            )
            socket = "docker.sock" in source or "podman.sock" in source
        else:
            findings.append(
                _finding(
                    SourcePolicyCode.VOLUMES_INVALID,
                    path,
                    None,
                    "Compose volume syntax is invalid",
                )
            )
            continue
        if host_bind or socket:
            findings.append(
                _finding(
                    SourcePolicyCode.HOST_BIND,
                    path,
                    None,
                    "host bind mounts and container-engine sockets are forbidden",
                )
            )
    return findings


def _finding(
    code: str, path: str, line: int | None, detail: str
) -> SourcePolicyFinding:
    return SourcePolicyFinding(code, path, line, detail)

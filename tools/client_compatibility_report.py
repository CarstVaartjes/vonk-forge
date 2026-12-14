"""Report what a published vonkctl would refuse from this Controller.

vonkctl up to 1.0.x validates every Controller response strictly against the
OpenAPI it was built with; later releases read answers through the generated
models, which refuse a subset of that (a missing required field, a new word in
a set the CLI decides by), so this strict comparison stays a safe upper bound.
A response shape that this Controller may send and that a published vonkctl's
contract rejects is a break that the installed CLI meets
after the deploy (incident 2026-11-08). This tool compares the two contracts
operation by operation and lists every such shape. A released vonkctl answers
such a break with ``controller.protocol_invalid``; a vonkctl that carries the
contract-mismatch check answers ``client.contract_mismatch`` with
``vonkctl update --apply``.

A channel named by ``--gate-channel`` is a gate from its 1.0 release on: the
stable channel supports the previous stable vonkctl for one minor, so a break
against a published release of major 1 or later exits 1. A 0.x release is only
reported, and so is every channel not named. Only a signature or digest that
does not verify (``CliUpdateIngressError``) fails closed, as in
``run_update``. Any other update error (a channel not published yet, whose
signed pointer answers 404; an outage after the bounded retries of the
download; an expired manifest; a release not yet observable) is a
``::warning::`` and does not fail: an outage waits, it does not fail.

    python tools/client_compatibility_report.py \\
        --candidate control/openapi.json \\
        --channel stable --channel dev --gate-channel stable

The candidate is the Controller's exact document (what it may send); the prior
is the copy a published vonkctl ships, with what it only reads opened
(``control_client.shown_words``).

``--prior PATH`` compares against a local contract instead of a published
channel and is never a gate.

Limits: the comparison reads a hand-written subset of JSON Schema: ``$ref``
to ``#/components/schemas``, ``type``, ``const``, ``enum``, ``properties``,
``additionalProperties: false``, ``required``, ``items``, ``anyOf``/``oneOf``,
``maxLength``/``minLength``, ``maximum``/``minimum``, ``maxItems`` and
``pattern``. Union alternatives are paired by component name, then by a
``kind`` constant, then by JSON type; an alternative paired only by type (a
new one) is read when any prior alternative takes it whole, as the generated
client tries each alternative in turn. Other keywords (``allOf``,
``prefixItems``, ``unevaluatedProperties``, ``patternProperties``, a schema
for ``additionalProperties``, ``exclusiveMinimum``/``exclusiveMaximum``,
``format``, ``if``/``then``/``else``) are ignored, so a break expressed only
through them is not reported, and a pairing by type can name a nearby
alternative. A clean report is evidence, not proof.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from cluster_profiles.cli_update import (
    _NOTICE_ORIGIN,
    INSTALLER_PUBLIC_KEY,
    CliUpdateError,
    CliUpdateIngressError,
    _download,
    _signed_release,
)

_REFERENCE = "#/components/schemas/"
_OPENAPI_MEMBER = "cluster_profiles/schemas/control-openapi.json"


class _Read(BaseModel):
    """The part of an OpenAPI document a response validator reads."""

    model_config = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)


class OpenApiSchemaNode(_Read):
    ref: str | None = Field(default=None, alias="$ref")
    type: str | list[str] | None = None
    const: JsonValue = None
    enum: list[JsonValue] | None = None
    properties: dict[str, OpenApiSchemaNode] = Field(default_factory=dict)
    additional_properties: bool | OpenApiSchemaNode | None = Field(
        default=None, alias="additionalProperties"
    )
    required: list[str] = Field(default_factory=list)
    items: OpenApiSchemaNode | None = None
    any_of: list[OpenApiSchemaNode] | None = Field(default=None, alias="anyOf")
    one_of: list[OpenApiSchemaNode] | None = Field(default=None, alias="oneOf")
    max_length: int | None = Field(default=None, alias="maxLength")
    min_length: int | None = Field(default=None, alias="minLength")
    max_items: int | None = Field(default=None, alias="maxItems")
    maximum: float | None = None
    minimum: float | None = None
    pattern: str | None = None

    def values(self) -> list[JsonValue] | None:
        """The finite values this node admits, when it names them."""
        if "const" in self.model_fields_set:
            return [self.const]
        return self.enum

    def types(self) -> set[str] | None:
        """The JSON types this node admits; None when it does not restrict them."""
        values = self.values()
        if values is not None:
            return {_json_type(value) for value in values}
        if isinstance(self.type, str):
            return {"number", "integer"} if self.type == "number" else {self.type}
        if isinstance(self.type, list):
            return set(self.type)
        return None

    def kind(self) -> JsonValue:
        tag = self.properties.get("kind")
        values = tag.values() if tag is not None else None
        return values[0] if values is not None and len(values) == 1 else None


class OpenApiMediaType(_Read):
    schema_: OpenApiSchemaNode | None = Field(default=None, alias="schema")


class OpenApiResponse(_Read):
    content: dict[str, OpenApiMediaType] = Field(default_factory=dict)


class OpenApiOperation(_Read):
    responses: dict[str, OpenApiResponse] = Field(default_factory=dict)
    observation_payload: OpenApiSchemaNode | None = Field(
        default=None, alias="x-vonk-observation-payload"
    )


class OpenApiPathItem(_Read):
    get: OpenApiOperation | None = None
    put: OpenApiOperation | None = None
    post: OpenApiOperation | None = None
    delete: OpenApiOperation | None = None
    patch: OpenApiOperation | None = None

    def operations(self) -> dict[str, OpenApiOperation]:
        found = {
            "get": self.get,
            "put": self.put,
            "post": self.post,
            "delete": self.delete,
            "patch": self.patch,
        }
        return {method: item for method, item in found.items() if item is not None}


class OpenApiComponents(_Read):
    schemas: dict[str, OpenApiSchemaNode] = Field(default_factory=dict)


class OpenApiDocument(_Read):
    """One OpenAPI document, read into typed nodes once."""

    paths: dict[str, OpenApiPathItem] = Field(default_factory=dict)
    components: OpenApiComponents = Field(default_factory=OpenApiComponents)

    def resolve(self, node: OpenApiSchemaNode) -> tuple[OpenApiSchemaNode, str | None]:
        name = None
        seen: set[str] = set()
        while node.ref is not None and node.ref.startswith(_REFERENCE):
            if node.ref in seen:
                break
            seen.add(node.ref)
            name = node.ref.removeprefix(_REFERENCE)
            node = self.components.schemas.get(name, OpenApiSchemaNode())
        return node, name

    def alternatives(
        self, node: OpenApiSchemaNode
    ) -> list[tuple[OpenApiSchemaNode, str | None]]:
        resolved, name = self.resolve(node)
        branches = resolved.any_of or resolved.one_of
        if branches is None:
            return [(resolved, name)]
        return [
            alternative
            for branch in branches
            for alternative in self.alternatives(branch)
        ]


def _json_type(value: JsonValue) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "array" if isinstance(value, list) else "object"


def _describe(node: OpenApiSchemaNode, name: str | None) -> str:
    if name is not None:
        return name
    types = node.types()
    return "|".join(sorted(types)) if types else "any value"


def _fits(prior: OpenApiSchemaNode, value: JsonValue) -> bool:
    if isinstance(value, str):
        if prior.max_length is not None and len(value) > prior.max_length:
            return False
        if prior.min_length is not None and len(value) < prior.min_length:
            return False
        return prior.pattern is None or re.search(prior.pattern, value) is not None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (prior.minimum is None or prior.minimum <= value) and (
            prior.maximum is None or value <= prior.maximum
        )
    return True


def _wider_bounds(
    prior: OpenApiSchemaNode, candidate: OpenApiSchemaNode, where: str
) -> Iterator[str]:
    uppers = (
        ("maxLength", prior.max_length, candidate.max_length),
        ("maximum", prior.maximum, candidate.maximum),
        ("maxItems", prior.max_items, candidate.max_items),
    )
    lowers = (
        ("minLength", prior.min_length, candidate.min_length),
        ("minimum", prior.minimum, candidate.minimum),
    )
    for bound, before, after in uppers:
        if before is not None and (after is None or after > before):
            yield f"{where}: {bound} {before} may now be {after}"
    for bound, before, after in lowers:
        if before is not None and (after is None or after < before):
            yield f"{where}: {bound} {before} may now be {after}"
    if prior.pattern is not None and candidate.pattern != prior.pattern:
        yield f"{where}: pattern changed"


def _match(
    known: list[tuple[OpenApiSchemaNode, str | None]],
    node: OpenApiSchemaNode,
    name: str | None,
) -> tuple[OpenApiSchemaNode | None, bool]:
    """The prior alternative ``node`` pairs with, and whether only by JSON type."""
    if name is not None:
        for prior, prior_name in known:
            if prior_name == name:
                return prior, False
    tag = node.kind()
    if tag is not None:
        for prior, _ in known:
            if prior.kind() == tag:
                return prior, False
    types = node.types()
    for prior, _ in known:
        accepted = prior.types()
        if accepted is None or (types is not None and types <= accepted):
            return prior, True
    return None, True


class _Comparison:
    def __init__(self, prior: OpenApiDocument, candidate: OpenApiDocument) -> None:
        self.prior = prior
        self.candidate = candidate
        #: Schema node pairs already compared in this operation: each is
        #: reported once per operation, and recursive schemas end.
        self.seen: set[tuple[int, int]] = set()

    def schema(
        self, prior: OpenApiSchemaNode, candidate: OpenApiSchemaNode, where: str
    ) -> Iterator[str]:
        """Shapes ``candidate`` admits that ``prior`` refuses."""
        known = self.prior.alternatives(prior)
        for node, name in self.candidate.alternatives(candidate):
            match, by_type = _match(known, node, name)
            if match is None:
                yield f"{where}: may now be {_describe(node, name)}"
                continue
            pair = (id(match), id(node))
            if pair in self.seen:
                continue
            self.seen.add(pair)
            found = list(self._single(match, node, where))
            # An alternative the prior does not name (a new one) is read as any
            # prior alternative that takes it whole, as the generated client
            # tries each in turn. A known alternative is held to its own pair.
            if (
                found
                and by_type
                and any(
                    self._takes(prior, node, where)
                    for prior, _ in known
                    if prior is not match
                )
            ):
                continue
            yield from found

    def _takes(
        self, prior: OpenApiSchemaNode, candidate: OpenApiSchemaNode, where: str
    ) -> bool:
        """Whether ``prior`` takes every shape of ``candidate``; ``seen`` is kept."""
        seen = set(self.seen)
        try:
            return next(self._single(prior, candidate, where), None) is None
        finally:
            self.seen = seen

    def _single(
        self, prior: OpenApiSchemaNode, candidate: OpenApiSchemaNode, where: str
    ) -> Iterator[str]:
        accepted, sent = prior.types(), candidate.types()
        if accepted is not None and (sent is None or not sent <= accepted):
            yield f"{where}: type {sorted(accepted)} may now be {sorted(sent or {'any'})}"
            return
        allowed, finite = prior.values(), candidate.values()
        if allowed is not None:
            if finite is None:
                yield f"{where}: was one of {allowed}, may now be any value"
            elif extra := [value for value in finite if value not in allowed]:
                yield f"{where}: may now be {extra}"
        if finite is not None:
            # Known values: each must fit the prior bounds, whatever the
            # candidate declares about them.
            if refused := [value for value in finite if not _fits(prior, value)]:
                yield f"{where}: may now be {refused}"
        else:
            yield from _wider_bounds(prior, candidate, where)
        closed = prior.additional_properties is False
        for name, schema in candidate.properties.items():
            if name in prior.properties:
                yield from self.schema(
                    prior.properties[name], schema, f"{where}.{name}"
                )
            elif closed:
                yield f"{where}: new property {name!r}"
        for name in prior.required:
            if name not in candidate.required:
                yield f"{where}: {name!r} may now be absent"
        if prior.items is not None and candidate.items is not None:
            yield from self.schema(prior.items, candidate.items, f"{where}[]")

    def operation(
        self, prior: OpenApiOperation, candidate: OpenApiOperation, where: str
    ) -> Iterator[str]:
        self.seen.clear()
        if candidate.observation_payload is not None:
            yield from self.schema(
                prior.observation_payload or OpenApiSchemaNode(),
                candidate.observation_payload,
                f"{where} payload",
            )
        for status, response in candidate.responses.items():
            known = prior.responses.get(status, prior.responses.get("default"))
            if known is None:
                yield f"{where} {status}: status undocumented in the prior contract"
                continue
            for media_type, content in response.content.items():
                media = known.content.get(media_type)
                if media is None:
                    yield f"{where} {status}: media type {media_type} undocumented"
                elif content.schema_ is not None:
                    yield from self.schema(
                        media.schema_ or OpenApiSchemaNode(),
                        content.schema_,
                        f"{where} {status}",
                    )


def breaks(prior: JsonValue, candidate: JsonValue) -> list[str]:
    """Every response shape ``candidate`` may send that ``prior`` refuses.

    Only operations the prior contract knows matter: a client never calls a
    route it does not have.
    """

    # A published client reads its bundled contract as shipped: the word sets
    # it only shows are already open there (control_client.shown_words).
    comparison = _Comparison(
        OpenApiDocument.model_validate(prior),
        OpenApiDocument.model_validate(candidate),
    )
    found: list[str] = []
    for template, item in sorted(comparison.prior.paths.items()):
        sent_item = comparison.candidate.paths.get(template)
        sent = sent_item.operations() if sent_item is not None else {}
        for method, operation in item.operations().items():
            where = f"{method.upper()} {template}"
            if method in sent:
                found.extend(comparison.operation(operation, sent[method], where))
            else:
                found.append(f"{where}: route removed")
    return list(dict.fromkeys(found))


def _published_contract(channel: str) -> tuple[str, str, JsonValue]:
    """The label, release version and OpenAPI of the signed CLI wheel of ``channel``."""

    release, base = _signed_release(
        channel=channel,
        public_key=INSTALLER_PUBLIC_KEY,
        origin=_NOTICE_ORIGIN,
        download=_download,
    )
    artifact = release["artifacts"]["cli-wheel"]  # type: ignore[index]
    wheel = _download(f"{base}/{artifact['path']}", artifact["size"])
    if hashlib.sha256(wheel).hexdigest() != artifact["sha256"]:
        raise CliUpdateIngressError("CLI wheel digest is invalid")
    with zipfile.ZipFile(io.BytesIO(wheel)) as archive:
        document = json.loads(archive.read(_OPENAPI_MEMBER))
    label = f"{channel} {release['version']} ({release['source_sha']})"
    return label, str(release["version"]), document


def _major(version: str) -> int:
    return int(version.split(".", 1)[0])


def _report(label: str, found: list[str]) -> str:
    if not found:
        return f"### {label}\n\nNo response shape it would refuse.\n"
    lines = "\n".join(f"- {item}" for item in found)
    return (
        f"### {label}\n\n{len(found)} response shape(s) it would refuse. A "
        "released vonkctl answers them with `controller.protocol_invalid`; one "
        "with the contract-mismatch check answers `client.contract_mismatch` "
        "and `vonkctl update --apply`.\n\n"
        f"{lines}\n"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report what a published vonkctl would refuse."
    )
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--channel", action="append", default=[])
    parser.add_argument("--prior", type=Path, action="append", default=[])
    parser.add_argument("--gate-channel", action="append", default=[])
    args = parser.parse_args(argv)
    candidate = json.loads(args.candidate.read_text())
    print("## Published vonkctl against this Controller's responses\n")
    for path in args.prior:
        print(_report(str(path), breaks(json.loads(path.read_text()), candidate)))
    failed = False
    for channel in args.channel:
        gated = channel in args.gate_channel
        try:
            label, version, prior = _published_contract(channel)
        except Exception as error:
            # Only an unverified signature or digest fails closed; any other
            # update error is an outage that waits.
            waits = isinstance(error, CliUpdateError) and not isinstance(
                error, CliUpdateIngressError
            )
            if gated and not waits:
                raise
            if waits:
                print(f"::warning::{channel} contract unavailable: {error}")
            print(f"### {channel}\n\nPublished contract unavailable: {error}\n")
            continue
        found = breaks(prior, candidate)
        print(_report(label, found))
        if gated and found:
            if _major(version) >= 1:
                failed = True
            else:
                print(f"{channel} {version} is before 1.0: reported, not gated.\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

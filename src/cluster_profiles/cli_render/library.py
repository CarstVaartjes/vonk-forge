"""Terminal presentation for library responses."""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import quote

from cluster_profiles.cli_render.common import (
    _bytes,
    _field,
    _freshness,
    _object,
    _optional,
    _records,
    _swap_of,
    _swap_shortfall,
    _table,
    _text,
    _time,
    _utc,
    _waiting,
    _words,
)
from cluster_profiles.cli_render.progress import progress_line
from cluster_profiles.cli_render.vocabulary import (
    NOT_REPORTED,
    capability_label,
    probe_lane_label,
    probe_suite_meaning,
    status_meaning,
    status_verified,
)
from cluster_profiles.cli_states_generated import (
    ACTION_CANCEL,
    ACTION_DOWNLOAD,
    ACTION_FOLLOW,
    ACTION_REMOVE,
    LIVE_LIFECYCLE_STATES,
    UNKNOWN,
    QualificationOutcome,
    QualificationStatus,
)
from cluster_profiles.cli_telemetry_render import size as _size
from cluster_profiles.control_client.errors import ControlMalformedResponse
from cluster_profiles.generated_control.models.library_model_display import (
    LibraryModelDisplay,
)
from cluster_profiles.generated_control.models.library_resource_projection import (
    LibraryResourceProjection,
)
from cluster_profiles.generated_control.models.model_cache_usage import ModelCacheUsage
from cluster_profiles.generated_control.models.published_qualification_status_view import (
    PublishedQualificationStatusView,
)
from cluster_profiles.generated_control.models.qualification_evidence_record import (
    QualificationEvidenceRecord,
)
from cluster_profiles.generated_control.types import Unset


class LibraryNoun(StrEnum):
    MODEL = "model"
    RECIPE = "recipe"


def _qualification(value: object) -> PublishedQualificationStatusView | None:
    """The published hardware status; informative, so unreadable is absent."""
    if not isinstance(value, Mapping):
        return None
    try:
        return PublishedQualificationStatusView.from_dict(value)
    except KeyError, TypeError, ValueError:
        return None


def _qualification_status(value: object) -> str:
    """The status word; a missing or unknown status is not yet verified."""
    view = _qualification(value)
    if view is None or view.status not in QualificationStatus:
        return QualificationStatus.NOT_YET_VERIFIED
    return view.status


def _qualification_evidence(value: object) -> tuple[str, str] | None:
    """The newest published evidence as one labelled line, if there is any."""
    view = _qualification(value)
    if view is None:
        return None
    records = [
        record
        for record in (view.last_pass, view.last_failure)
        # An outcome newer than this vonkctl is no evidence it can label.
        if isinstance(record, QualificationEvidenceRecord)
        and record.outcome in QualificationOutcome
    ]
    if not records:
        reason = view.reason
        return ("Not verified because", reason) if isinstance(reason, str) else None
    record = max(records, key=lambda evidence: evidence.tested_at)
    tested = _utc(record.tested_at)
    if record.outcome == QualificationOutcome.PASSED:
        count = record.platform.spark_count
        sparks = f" on {count} Spark{'s' if count != 1 else ''}"
        # What changed since that pass: the update awaits a re-test.
        changed = ", ".join(view.changed if isinstance(view.changed, list) else [])
        updated = f"; updated since ({changed}), awaiting re-test" if changed else ""
        return ("Last passed", f"{tested}{sparks}{updated}")
    return ("Last failure", f"{record.cause_summary} ({tested})")


def _capability_words(value: object) -> str:
    """The capabilities by their published labels; none declared is not reported."""
    if not isinstance(value, list):
        return _words(value)
    return ", ".join(capability_label(_text(name)) for name in value) or NOT_REPORTED


def _probe_measure(measure: Mapping[str, object]) -> str:
    """One lane's measured figures, with every value the contract carries."""
    kind = measure.get("kind")
    if kind == "decode":
        parts = [f"{_text(measure.get('output_tokens'))} tokens"]
        if measure.get("reasoning_tokens") is not None:
            parts.append(f"{_text(measure.get('reasoning_tokens'))} reasoning tokens")
        if measure.get("tokens_per_second") is None:
            parts.append("rate not reported")
        else:
            parts.append(f"{_text(measure.get('tokens_per_second'))} tokens/s")
        parts.append(f"first token {_text(measure.get('ttft_ms'))} ms")
        parts.append(f"last token {_text(measure.get('last_token_ms'))} ms")
        if measure.get("temperature") is not None:
            parts.append(f"temperature {_text(measure.get('temperature'))}")
        return ", ".join(parts)
    if kind == "prefill":
        parts = []
        if measure.get("prompt_tokens") is not None:
            parts.append(f"{_text(measure.get('prompt_tokens'))} prompt tokens")
        parts.append(f"first token {_text(measure.get('ttft_ms'))} ms")
        if measure.get("prefill_tokens_per_second") is not None:
            parts.append(f"{_text(measure.get('prefill_tokens_per_second'))} tokens/s")
        else:
            parts.append("prefill rate not reported")
        if measure.get("replay_ttft_ms") is not None:
            parts.append(
                f"replay first token {_text(measure.get('replay_ttft_ms'))} ms"
            )
        if measure.get("replay_speedup") is not None:
            parts.append(f"replay speedup {_text(measure.get('replay_speedup'))}x")
        return ", ".join(parts)
    if kind == "burst":
        parts = [
            f"{_text(measure.get('requests'))} requests",
            f"{_text(measure.get('output_tokens'))} tokens each",
        ]
        if measure.get("aggregate_tokens_per_second") is not None:
            parts.append(
                f"{_text(measure.get('aggregate_tokens_per_second'))} tokens/s together"
            )
        else:
            parts.append("aggregate rate not reported")
        parts.append(f"longest gap {_text(measure.get('max_gap_ms'))} ms")
        parts.append(f"last token {_text(measure.get('last_token_ms'))} ms")
        return ", ".join(parts)
    if kind == "check":
        passed = measure.get("passed")
        outcome = (
            "passed"
            if passed is True
            else "failed"
            if passed is False
            else _text(passed)
        )
        return f"{outcome}, latency {_text(measure.get('latency_ms'))} ms"
    if kind == "throughput":
        return (
            f"{_text(measure.get('items'))} items, "
            f"{_text(measure.get('items_per_second'))} items/s, "
            f"latency {_text(measure.get('latency_ms'))} ms"
        )
    if kind == "real-time":
        return (
            f"{_text(measure.get('audio_seconds'))} s audio, "
            f"latency {_text(measure.get('latency_ms'))} ms, "
            f"real-time factor {_text(measure.get('real_time_factor'))}"
        )
    if kind == "latency":
        parts = [f"latency {_text(measure.get('latency_ms'))} ms"]
        if measure.get("output_tokens") is not None:
            parts.append(f"{_text(measure.get('output_tokens'))} output tokens")
        return ", ".join(parts)
    details = [
        f"{key}={_text(item)}"
        for key, item in sorted(measure.items())
        if key != "kind" and not isinstance(item, Mapping | list | tuple)
    ]
    return _text(kind) + (f" ({', '.join(details)})" if details else "")


def _quick_probe_result(heading: str, result: Mapping[str, object]) -> None:
    suite = _text(result.get("suite"))
    print(heading)
    _field("Probe suite", suite)
    if (meaning := probe_suite_meaning(suite)) is not None:
        _field("Meaning", meaning)
    _field("Measured", _time(result.get("measured_at")))
    if result.get("cold_first_request_ms") is not None:
        _field("Cold first request", f"{_text(result.get('cold_first_request_ms'))} ms")
    lanes = result.get("lanes")
    if not isinstance(lanes, list):
        return
    for lane in lanes:
        if not isinstance(lane, Mapping):
            continue
        lane_word = _text(lane.get("lane"))
        label = probe_lane_label(lane_word)
        measure = lane.get("measure")
        if isinstance(measure, Mapping):
            print(f"  {label}: {_probe_measure(measure)}")
        elif lane.get("gap") is not None:
            print(f"  {label}: not measured ({_text(lane.get('gap'))})")


def _quick_probe(value: object) -> None:
    """Our own quick probe: standard choices first, measured variants below."""
    if not isinstance(value, Mapping):
        return
    results: list[tuple[str, Mapping[str, object]]] = []
    standard = value.get("standard")
    if isinstance(standard, Mapping):
        results.append(("Standard choices", standard))
    variants = value.get("variants")
    if isinstance(variants, list):
        for variant in variants:
            if not isinstance(variant, Mapping):
                continue
            probe = variant.get("probe")
            if not isinstance(probe, Mapping):
                continue
            choices = variant.get("non_default_choices")
            label = (
                ", ".join(
                    f"{_text(name)}={_text(chosen)}"
                    for name, chosen in sorted(choices.items())
                )
                if isinstance(choices, Mapping)
                else ""
            )
            results.append((f"Variant: {label}" if label else "Variant", probe))
    if not results:
        return
    print()
    print("Measured by Vonk Forge")
    for heading, result in results:
        _quick_probe_result(heading, result)


def _library_item(item: Mapping[str, object], noun: str, *, detail: bool) -> None:
    identity = _object(item.get("identity"), "identity")
    local = _object(item.get("local"), "local")
    resources = LibraryResourceProjection.from_dict(
        _object(item.get("resources"), "resources")
    )
    name = identity.get("title") if noun == LibraryNoun.RECIPE else identity.get("slug")
    _table(
        (
            noun.upper(),
            "IMAGE CACHE" if noun == LibraryNoun.RECIPE else "CONTROLLER CACHE",
            "RUNNING ON",
        ),
        [(name, _cache_word(local.get("controller")), _words(local.get("running_on")))],
    )
    selector = item.get("selector")
    print(f"USE {_text(selector)}")
    _field("Capabilities", _capability_words(item.get("usage")))
    _field("Disk", _bytes(resources.disk_bytes))
    if noun == LibraryNoun.MODEL:
        raw_usage = _optional(item.get("cache_usage"), "cache_usage")
        if raw_usage:
            _model_storage_note(ModelCacheUsage.from_dict(raw_usage))
    _field("Memory", _bytes(resources.memory_bytes))
    if isinstance(resources.load_peak_bytes, int):
        _field("Load peak", _bytes(resources.load_peak_bytes))
    if isinstance(resources.minimum_swap_bytes, int):
        _field("Minimum swap", _bytes(resources.minimum_swap_bytes))
    if noun == "recipe":
        assessment = _optional(item.get("assessment"), "assessment")
        if assessment:
            explained: set[str] = set()
            for key, label in (
                ("fleet_fit", "Fleet fit"),
                ("cache", "Exact Controller assets"),
                ("readiness", "Readiness"),
            ):
                check = _object(assessment.get(key), key)
                _field(label, _check_word(key, check, assessment))
                for reason in _records(check, "reasons"):
                    explanation = (
                        f"{_text(reason.get('code'))}: {_text(reason.get('detail'))}"
                    )
                    if explanation not in explained:
                        _field("Reason", explanation)
                        if (evidence := _swap_of(reason.get("swap"))) is not None:
                            print(_swap_shortfall(evidence))
                        explained.add(explanation)
            group = _optional(assessment.get("group"), "group")
            if group:
                _field(
                    "Candidate Sparks",
                    _words([node.get("node_id") for node in _records(group, "nodes")]),
                )
            _field("Assessed", _time(assessment.get("observed_at")))
        else:
            _field("Readiness", "not assessed")
        # Informative only: the published hardware status never gates a step.
        status = _qualification_status(item.get("qualification"))
        _field("Qualification", status)
        if (meaning := status_meaning(status)) is not None:
            _field("Meaning", meaning)
        if (evidence := _qualification_evidence(item.get("qualification"))) is not None:
            _field(*evidence)
    preparation = _optional(local.get("preparation"), "preparation")
    if preparation:
        _field("Preparation", preparation.get("state"))
        _field("Progress", progress_line({"progress": preparation}))
        _waiting(preparation)
    # The Controller decides which actions apply; the web UI reads the same field.
    # A preparation is a model-cache operation for a model and for a recipe alike.
    actions = item.get("actions")
    if not isinstance(actions, list):
        raise ControlMalformedResponse("actions observation is unavailable")
    operation = preparation.get("operation_id")
    if operation:
        if ACTION_FOLLOW in actions:
            _field(
                "Next", f"vonkctl model progress {shlex.quote(str(operation))} --follow"
            )
        if ACTION_CANCEL in actions:
            _field(
                "Cancel", f"vonkctl model cancel {shlex.quote(str(operation))} --yes"
            )
    if isinstance(selector, str):
        if ACTION_DOWNLOAD in actions:
            _field("Next", f"vonkctl {noun} download {shlex.quote(selector)}")
        if ACTION_REMOVE in actions:
            _field("Remove", _remove_command(noun, selector))
    if local.get("controller") == UNKNOWN:
        print(
            "Cache availability is unknown; inspect the Controller before preparing assets."
        )
    if detail:
        _field("Publisher", identity.get("publisher"))
        _field("Content digest", identity.get("content_sha256"))
        _field("Updated", _time(item.get("updated_at")))
        if noun == "recipe":
            _field("Required Sparks", item.get("node_count"))
            _field("Engine", item.get("engine"))
            _field("Creator", item.get("creator"))
            _field("Models", _words(item.get("model_selectors")))
            _recipe_options(_optional(item.get("projected"), "projected"))
            _quick_probe(item.get("quick_probe"))
            _recipe_alternatives(item)
        else:
            _field("Variant", item.get("variant"))
            _field("Quantization", item.get("quantization"))


def _remove_command(noun: str, selector: str) -> str:
    quoted = shlex.quote(selector)
    if noun == LibraryNoun.MODEL:
        return f"vonkctl model remove {quoted} --fleet"
    return f"vonkctl recipe remove {quoted} --review"


def _cache_word(value: object) -> str:
    return _text(value).replace("_", " ")


def _needs_download(assessment: Mapping[str, object]) -> bool:
    """True when the only thing missing is the cache, not a real blocker."""
    readiness = _optional(assessment.get("readiness"), "readiness")
    cache = _optional(assessment.get("cache"), "cache")
    fit = _optional(assessment.get("fleet_fit"), "fleet_fit")
    reasons = _records(readiness, "reasons")
    return (
        readiness.get("state") == "blocked"
        and cache.get("state") == "blocked"
        and fit.get("state") != "blocked"
        and bool(reasons)
        and all(reason.get("code") == "library.cache_missing" for reason in reasons)
    )


def _check_word(
    key: str, check: Mapping[str, object], assessment: Mapping[str, object]
) -> object:
    """Name an assessment check; a missing download is not a blocker."""
    if key == "cache" and check.get("state") == "blocked":
        reasons = _records(check, "reasons")
        if reasons and all(r.get("code") == "library.cache_missing" for r in reasons):
            return "not cached"
    if key == "readiness" and _needs_download(assessment):
        return "needs download"
    return check.get("state")


def _alternative_line(alternative: Mapping[str, object]) -> str:
    """One comparable line: engine, Sparks, creator, version, cache and fit."""
    sparks = alternative.get("node_count")
    fit = {
        "ready": "fits fleet",
        "blocked": "does not fit fleet",
    }.get(_text(alternative.get("fits_fleet")), "fit unknown")
    return (
        f"{_text(alternative.get('selector'))}  "
        f"{_text(alternative.get('engine'))}, "
        f"{_text(sparks)} Spark{'s' if sparks != 1 else ''}, "
        f"{_text(alternative.get('creator') or 'unknown creator')}, "
        f"v{_text(alternative.get('version'))}, "
        f"{_cache_word(alternative.get('cache'))}, {fit}"
    )


def _recipe_links(detail: object) -> None:
    """Where the recipe comes from, in the dashboard's words. Licences are information only.

    Only the model displays are parsed into the generated model; the rest is read as plain
    fields.
    """
    payload = _object(detail, "recipe detail")
    identity = _object(payload.get("identity"), "identity")
    publisher = quote(_text(identity.get("publisher")), safe="")
    slug = quote(_text(identity.get("slug")), safe="")
    _field(
        "Creator and details on vonkforge.ai",
        f"https://vonkforge.ai/recipes/{publisher}/{slug}",
    )
    provenance = _optional(
        _object(payload.get("document"), "document").get("provenance"), "provenance"
    )
    source = provenance.get("source_reference")
    if isinstance(source, str) and source:
        _field("Recipe source", source)
    for model in _records(payload, "model_documents"):
        if model.get("model_display") is None:
            continue
        display = LibraryModelDisplay.from_dict(
            dict(_object(model["model_display"], "model_display"))
        )
        license_ = display.license_
        _field(
            f"{display.model_title} licence",
            f"{license_.spdx} (terms: {license_.url})",
        )
        limits = license_.territorial_restrictions
        if limits is not None and not isinstance(limits, Unset):
            _field(
                f"Regional limits ({_words(limits.denied_jurisdictions)})",
                limits.notice,
            )


def _recipe_alternatives(item: Mapping[str, object]) -> None:
    """Other recipes for the same model, with a command to open each."""
    alternatives = item.get("alternatives")
    if not isinstance(alternatives, list) or not alternatives:
        return
    print("Other recipes for this model")
    for alternative in alternatives:
        if isinstance(alternative, Mapping):
            print(f"  {_alternative_line(alternative)}")
    print("  Compare: vonkctl recipe detail <recipe>")


def _model_storage_note(usage: ModelCacheUsage) -> None:
    _field("Unique bytes", _bytes(usage.unique_bytes))
    _field("Shared bytes", _bytes(usage.shared_bytes))
    if isinstance(usage.retained_revisions, list):
        for revision in usage.retained_revisions:
            print(
                f"  Previous revision retained because {', '.join(revision.owners)}; "
                f"{_bytes(revision.unique_bytes)} unique"
            )


def _library_row(item: Mapping[str, object], noun: str) -> list[object]:
    local = _object(item.get("local"), "local")
    resources = _object(item.get("resources"), "resources")
    preparation = _optional(local.get("preparation"), "preparation")
    cache = _cache_word(local.get("controller"))
    if preparation.get("state") in LIVE_LIFECYCLE_STATES:
        cache = progress_line(
            {"progress": preparation, "blockers": preparation.get("blockers")}
        ).replace(" | ", ": ")
    running = local.get("running_on")
    row: list[object] = [
        item.get("selector"),
        cache,
        _size(resources.get("disk_bytes")),
        f"{len(running)} Spark{'s' if len(running) != 1 else ''}"
        if isinstance(running, list) and running
        else "no",
    ]
    if noun == LibraryNoun.MODEL:
        raw_usage = _optional(item.get("cache_usage"), "cache_usage")
        usage = ModelCacheUsage.from_dict(raw_usage) if raw_usage else None
        row.extend(
            [
                _size(usage.unique_bytes if usage is not None else None),
                _size(usage.shared_bytes if usage is not None else None),
            ]
        )
    if noun == "recipe":
        assessment = _optional(item.get("assessment"), "assessment")
        readiness = _optional(assessment.get("readiness"), "readiness")
        row.insert(1, item.get("node_count"))
        row.append(
            _check_word("readiness", readiness, assessment)
            if readiness
            else "not assessed"
        )
        row.append(_qualification_status(item.get("qualification")))
    return row


_LIBRARY_FILTER_FLAGS = (
    "cached",
    "model",
    "search",
    "usage",
    "family",
    "version",
    "quantization",
    "publisher",
    "alignment",
    "sparks",
    "engine",
    "creator",
    "updated_since",
    "ready",
    "fits_fleet",
)


def _applied_filters(payload: Mapping[str, object]) -> list[str]:
    """The filters the Controller applied, as the flags that set them."""
    filters = _optional(payload.get("filters"), "filters")
    applied: list[str] = []
    for key in _LIBRARY_FILTER_FLAGS:
        value = filters.get(key)
        flag = "--" + key.replace("_", "-")
        if value is True:
            applied.append(flag)
        elif isinstance(value, list):
            applied.extend(f"{flag} {_text(item)}" for item in value)
        elif isinstance(value, str) and value:
            applied.append(f"{flag} {value}")
    return applied


def _model_counts(rows: Sequence[Any]) -> tuple[int, int]:
    """Models and exact variants among model rows, as the web Library counts them.

    A Model is the display lineage ``family/line/model``; quantizations and other
    variants fold into it. A model with no lineage (a helper, drafter or encoder)
    is not a Model and is left out of both counts. The shared vector
    ``tests/fixtures/library-model-count.json`` pins the rule for web and vonkctl.
    """
    models: set[tuple[str, str, str]] = set()
    variants: set[tuple[str, str, str]] = set()
    for row in rows:
        display = row["model_display"]
        # lineage is optional and omitted from the response when absent.
        lineage = display.get("lineage") if display is not None else None
        if lineage is None:
            continue
        models.add((lineage["family"], lineage["line"], lineage["model"]))
        identity = row["identity"]
        variants.add(
            (identity["publisher"], identity["slug"], identity["content_sha256"])
        )
    return len(models), len(variants)


class _Row(Protocol):
    def get(self, key: str, /) -> object: ...


def ranked_recipes(rows: Sequence[_Row]) -> list[_Row]:
    """Every bare ``vonkctl recipe`` row: running first, then preparing, then the ones
    whose status the release vocabulary counts as verified (worked on hardware).

    The order only ranks; no row is dropped, whatever its qualification."""

    def flags(item: _Row) -> tuple[bool, bool, bool]:
        local = _object(item.get("local"), "local")
        preparation = _optional(local.get("preparation"), "preparation")
        return (
            bool(local.get("running_on")),
            preparation.get("state") in LIVE_LIFECYCLE_STATES,
            status_verified(_qualification_status(item.get("qualification"))),
        )

    return sorted(rows, key=lambda row: tuple(not flag for flag in flags(row)))


def _compact_table(labels: list[str], rows: list[list[object]]) -> None:
    """A table without the shared publisher prefix and without columns that never differ."""
    rendered = [[_text(value) for value in row] for row in rows]
    prefixes = {value.split("/", 1)[0] for value in (row[0] for row in rendered)}
    if len(prefixes) == 1 and all("/" in row[0] for row in rendered):
        print(f"Publisher: {prefixes.pop()}")
        for row in rendered:
            row[0] = row[0].split("/", 1)[1]
    same = [
        index
        for index in range(1, len(labels))
        if len(rendered) > 1 and len({row[index] for row in rendered}) == 1
    ]
    for index in same:
        _field(labels[index].title(), rendered[0][index])
    keep = [index for index in range(len(labels)) if index not in same]
    _table([labels[i] for i in keep], [[row[i] for i in keep] for row in rendered])


def _library(
    payload: Mapping[str, object], noun: str, *, detail: bool, wide: bool
) -> None:
    if noun == LibraryNoun.MODEL:
        observed = payload.get("storage_observed_at")
        _field(
            "Storage bytes",
            _freshness(observed, payload.get("generated_at"))
            if observed
            else "not observed",
        )
        reason = payload.get("storage_reason")
        if reason:
            error_type = payload.get("storage_error_type")
            _field(
                "Storage reason",
                _text(reason) + (f": {_text(error_type)}" if error_type else ""),
            )
        if payload.get("storage_refresh_seconds") is not None:
            _field(
                "Storage check cadence",
                f"every {_text(payload.get('storage_refresh_seconds'))}s",
            )
        if payload.get("storage_deadline_at") is not None:
            _field(
                "Storage observation deadline",
                _time(payload.get("storage_deadline_at")),
            )
    if detail:
        _library_item(payload, noun, detail=True)
        if noun == LibraryNoun.RECIPE:
            _recipe_links(payload)
        return
    rows = _records(payload, "models" if noun == LibraryNoun.MODEL else "recipes")
    cursor = payload.get("next_cursor")
    more = " (more available)" if isinstance(cursor, str) else ""
    library = _optional(payload.get("library"), "library")
    if library:
        print(
            f"Recipe library v{_text(library.get('version'))}, "
            f"updated {_time(library.get('updated_at'))}"
        )
    if noun == LibraryNoun.MODEL:
        models, variants = _model_counts(rows)
        print(f"Models: {models} ({variants} variants){more}")
    else:
        print(f"{noun.title()}s: {len(rows)}{more}")
    applied = _applied_filters(payload)
    if not rows:
        if applied:
            print(f"No {noun}s match {' '.join(applied)}.")
        else:
            print(f"The {noun} library is empty.")
    elif wide:
        for item in rows:
            print()
            _library_item(item, noun, detail=True)
    else:
        print()
        labels = [noun.upper(), "CACHE", "DISK", "RUNNING"]
        if noun == "recipe":
            labels.insert(1, "SPARKS")
            labels.extend(["READY", "QUALIFICATION"])
        if noun == LibraryNoun.MODEL:
            labels.extend(["UNIQUE", "SHARED"])
        if noun == LibraryNoun.RECIPE:
            _compact_table(labels, [_library_row(item, noun) for item in rows])
        else:
            _table(labels, [_library_row(item, noun) for item in rows])
        if noun == LibraryNoun.MODEL:
            for item in rows:
                raw_usage = _optional(item.get("cache_usage"), "cache_usage")
                if raw_usage:
                    usage = ModelCacheUsage.from_dict(raw_usage)
                    if (
                        isinstance(usage.retained_revisions, list)
                        and usage.retained_revisions
                    ):
                        print(f"  {_text(item.get('selector'))}")
                        _model_storage_note(usage)
        for item in rows:
            preparation = _optional(
                _object(item.get("local"), "local").get("preparation"), "preparation"
            )
            operation = preparation.get("operation_id")
            actions = item.get("actions") if operation else None
            if isinstance(actions, list) and ACTION_FOLLOW in actions:
                _field(
                    "Follow",
                    f"vonkctl model progress {shlex.quote(str(operation))} --follow",
                )
    print()
    if isinstance(cursor, str):
        shown = shlex.quote(cursor) if wide else "<cursor> (--wide prints it)"
        print(f"Next page: add --cursor {shown} with the same filters.")
    if not rows and applied:
        print(f"Next: vonkctl {noun} library  (no filters)")
    elif not rows:
        print("Next: vonkctl recipe sync-status  (when the catalog last synced)")
    else:
        print(f"Next: vonkctl {noun} detail <{noun}>  (--wide shows every field here)")


def _option_choices(value: object) -> None:
    """One line per option a recipe was assigned with (nothing without options)."""
    if isinstance(value, Mapping):
        for name, chosen in value.items():
            _field("Option", f"{_text(name)}={_text(chosen)}")


def _recipe_options(document: Mapping[str, object]) -> None:
    options = document.get("options")
    if not isinstance(options, list):
        return
    for option in options:
        if not isinstance(option, Mapping):
            continue
        _field("Option", f"{_text(option.get('name'))}: {_text(option.get('label'))}")
        if option.get("help"):
            print(f"  {_text(option['help'])}")
        for choice in option.get("choices") or []:
            if isinstance(choice, Mapping):
                marker = " (default)" if choice.get("default") else ""
                # The roles whose memory this choice replaces, with its own peak.
                memory = choice.get("memory")
                peaks = ", ".join(
                    f"{_text(role)} {_bytes(block.get('peak_bytes'))} peak"
                    for role, block in (
                        memory.items() if isinstance(memory, Mapping) else ()
                    )
                    if isinstance(block, Mapping)
                )
                print(
                    f"  - {_text(choice.get('value'))}{marker}: "
                    f"{_text(choice.get('label'))}" + (f" ({peaks})" if peaks else "")
                )
                if choice.get("help"):
                    print(f"    {_text(choice['help'])}")
        print(f"  Choose with: --option {_text(option.get('name'))}=VALUE")

import type { CatalogSyncStatus } from "../api/types";
import { PHASE_WORDS, WAIT_WORDS, WaitReason } from "../api/vocabulary.generated";

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** The one calendar-date format of the Controller: "20 Nov 2026" (day, short month, year), in local time. */
export function formatDate(value: Date): string {
  return `${value.getDate()} ${MONTHS[value.getMonth()]} ${value.getFullYear()}`;
}

export function exactTime(value: string): string | null {
  const parsed = new Date(value);
  if (!Number.isFinite(parsed.getTime())) return null;
  return `${formatDate(parsed)}, ${new Intl.DateTimeFormat("en-GB", { timeStyle: "long" }).format(parsed)}`;
}

export function relativeTime(value: string, now: Date): string | null {
  const parsed = new Date(value);
  if (!Number.isFinite(parsed.getTime())) return null;
  const seconds = Math.round((parsed.getTime() - now.getTime()) / 1000);
  const formatter = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  const ranges: Array<[number, Intl.RelativeTimeFormatUnit]> = [
    [60, "second"],
    [60, "minute"],
    [24, "hour"],
    [7, "day"],
  ];
  let valueAtRange = seconds;
  for (const [boundary, unit] of ranges) {
    if (Math.abs(valueAtRange) < boundary) return formatter.format(valueAtRange, unit);
    valueAtRange = Math.round(valueAtRange / boundary);
  }
  return formatter.format(valueAtRange, "week");
}

/** A UTC timestamp in the form `vonkctl` prints ("2026-11-12 08:00:00Z"), for text shared with the CLI. */
export function utcTime(value: string): string | null {
  const parsed = new Date(value);
  if (!Number.isFinite(parsed.getTime())) return null;
  return `${parsed.toISOString().slice(0, 19).replace("T", " ")}Z`;
}

/** The one rule for when a sync run happened: when it finished, else when it started. */
export function lastSyncAt(status: Pick<CatalogSyncStatus, "completed_at" | "created_at">) {
  return status.completed_at ?? status.created_at;
}

/** A progress phase in plain words, from the one generated table; an unknown phase shows as sent. */
export function phaseWords(phase: string): string {
  return PHASE_WORDS[phase] ?? phase;
}

/** Why work waits: the step for a pending dependency, the plain words for a known wait, else the code. */
export function waitWords(code: string, phase?: string): string {
  if (code === WaitReason.DEPENDENCY_PENDING && phase) {
    const words = phaseWords(phase);
    return words.charAt(0).toLowerCase() + words.slice(1);
  }
  return WAIT_WORDS[code] ?? code;
}

/**
 * A named secret: the name with its separator, then the value. A quoted name, as in
 * a JSON dump, counts with a quoted, wrapped or unquoted value except an empty
 * string or `None`/`null`; a tuple or flag pair separates with a comma. The shared
 * vector `opaque-value-redaction-v1.json` holds every redactor to this rule.
 */
const SECRET_NAMES =
  "authorization|api[ _-]?key|cookie|credential(?:s)?|passw(?:or)?d|private[ _-]?key|secret[_-]?key|secret|token";
const QUOTED = String.raw`(?:\\*'(?:[^'\\]|\\.)*\\*'|\\*"(?:[^"\\]|\\.)*\\*")`;
const QUOTED_VALUE = `(?:[bBrRuU]{0,2}${QUOTED})`;
const ATOM = String.raw`(?:[^()\[\]{}'"\\]+|\\.|${QUOTED_VALUE})`;
const INNER = String.raw`(?:${ATOM}|\[${ATOM}*\]|\{${ATOM}*\}|\(${ATOM}*\))*`;
const CONTAINER = String.raw`(?:\[${INNER}\]|\{${INNER}\}|\(${INNER}\))`;
const CALL = String.raw`[A-Za-z_][A-Za-z0-9_]*\([^()]*\)`;
const NAMED_VALUE = String.raw`(?!(?:\\*''|\\*"")(?=[\s,;}\]\)]|$))(?!(?:None|null)(?![\w]))(?:${CONTAINER}|${CALL}|${QUOTED_VALUE}[^\s,;}}\]\)]*|[^\s,;}}\]\)]+)`;
const NAMED_SEPARATOR = String.raw`(?:\s*[:=]\s*|\\*['"]\s*(?:[:=]|,)\s*|\s*,\s*)`;
const NAME_AFTER_SCHEME = String.raw`[\\'"]*(?:\w{1,32}[_-])?(?:${SECRET_NAMES})${NAMED_SEPARATOR}(?=[^\s,;])`;
const NAMED_SECRET = new RegExp(
  `(?<![a-z0-9])((?:${SECRET_NAMES})${NAMED_SEPARATOR})${NAMED_VALUE}`,
  "gi",
);

/** An authorization value; not the name of a secret that follows, which the rule above hides. */
const AUTHORIZATION = new RegExp(
  String.raw`(authorization\s*:\s*(?:bearer|basic)\s+)(?!${NAME_AFTER_SCHEME})(?=[^\s,;])[^\s,;]+`,
  "gi",
);

/** Bound untrusted error text and remove credentials before rendering it. */
export function safeErrorText(value: string, maximum = 512): string {
  const text = value
    .replaceAll("\u0000", "")
    .replace(AUTHORIZATION, "$1<redacted>")
    .replace(NAMED_SECRET, "$1<redacted>")
    .replace(/https?:\/\/\S+/g, (url) => (/\?./.test(url) ? "<signed-url-redacted>" : url))
    .trim();
  return text.length > maximum ? `${text.slice(0, maximum - 15)}…<truncated>` : text;
}

/** Failure notice text that always names the request, so support can find the call. */
export function failureNotice(message: string, requestId: string): string {
  const text = safeErrorText(message, 256);
  return /request ID/i.test(text) ? text : `${text} (request ID ${requestId})`;
}

/** Safe text for a caught value: its message when it is an Error, else the fallback. */
export function errorText(error: unknown, fallback: string): string {
  return safeErrorText(error instanceof Error ? error.message : fallback);
}

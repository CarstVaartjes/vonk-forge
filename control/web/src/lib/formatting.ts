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
 * a JSON dump, counts when its value is quoted too. The shared vector
 * `opaque-value-redaction-v1.json` holds every redactor to this rule.
 */
const NAMED_SECRET =
  /((?:token|api[_-]?key|secret|password)(?:\s*[:=]\s*|\\?["']\s*:\s*(?=\\?["'][^"'\\])))(?:(?:\\".*?\\"|\\'.*?\\'|'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*"|'[^']*'|"[^"]*")[^\s,;]*|[^\s,;]+)/gi;

/** An authorization value; not the name of a secret that follows, which the rule above hides. */
const AUTHORIZATION =
  /(authorization\s*:\s*(?:bearer|basic)\s+)(?!["'\\]*(?:\w{1,32}[_-])?(?:token|api[_-]?key|secret|password)(?:\s*[:=]\s*|\\?["']\s*:\s*(?=\\?["'][^"'\\]))(?=[^\s,;]))[^\s,;]+/gi;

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

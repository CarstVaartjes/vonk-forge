/**
 * Artifact job parameter numbers keep their JSON token where a JavaScript
 * number cannot: integers beyond 2^53 (recipes declare seeds up to 2^63-1) and
 * integer-valued floats such as `7.0`, whose kind the Controller checks for an
 * enum parameter. Every other job number is a plain number. JSON.stringify
 * writes a raw token back unchanged.
 */
export type JobNumber = number | RawJSON;

// TC39 JSON.parse source text access, in every browser the admin app supports;
// TypeScript's lib does not declare it yet.
declare global {
  interface RawJSON {
    readonly rawJSON: string;
  }
  interface JSON {
    rawJSON(text: string): RawJSON;
    isRawJSON(value: unknown): value is RawJSON;
  }
}

/** The artifact job contract document; the one Control API read that needs exact tokens. */
export function parseJobJson(text: string): unknown {
  return JSON.parse(text, (_key, value: unknown, context?: { source?: string }) => {
    if (typeof value !== "number") return value;
    // Refuse rather than round where a browser lacks source access.
    if (typeof context?.source !== "string")
      throw new Error("This browser cannot keep exact job settings. Update your browser.");
    return String(value) === context.source ? value : JSON.rawJSON(context.source);
  });
}

export function isJobNumber(value: unknown): value is JobNumber {
  return typeof value === "number" || JSON.isRawJSON(value);
}

export function jobNumberText(value: JobNumber): string {
  return typeof value === "number" ? String(value) : value.rawJSON;
}

/** A typed whole number, exact at any size; anything else stays the text being edited. */
export function integerInput(text: string): JobNumber | string {
  if (!/^-?(?:0|[1-9][0-9]*)$/.test(text)) return text;
  const value = Number(text);
  return Number.isSafeInteger(value) ? value + 0 : JSON.rawJSON(text);
}

export function isJobInteger(value: unknown): boolean {
  return typeof value === "number"
    ? Number.isInteger(value)
    : JSON.isRawJSON(value) && /^-?(?:0|[1-9][0-9]*)$/.test(value.rawJSON);
}

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { expect, test } from "vitest";
import { formatDate, safeErrorText } from "./formatting";

test("a calendar date reads day, short month, year", () => {
  expect(formatDate(new Date(2026, 10, 20))).toBe("20 Nov 2026");
  expect(formatDate(new Date(2026, 8, 3))).toBe("3 Sep 2026");
});

test("error text hides a named secret as the shared vector says", () => {
  const vector = JSON.parse(
    readFileSync(
      resolve(
        import.meta.dirname,
        "../../../../agent_protocol/src/vonk_agent_protocol/vectors/opaque-value-redaction-v1.json",
      ),
      "utf8",
    ),
  ) as { named_secrets: { text: string; secret: string }[]; named_configuration: string[] };
  for (const { text, secret } of vector.named_secrets) {
    expect(safeErrorText(text)).not.toContain(secret);
  }
  for (const text of vector.named_configuration) {
    expect(safeErrorText(text)).toBe(text);
  }
});

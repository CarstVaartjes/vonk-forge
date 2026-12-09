import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { EmptyState, Estimate, EstimateTag, NoReading } from "./primitives";

const here = import.meta.dirname;
const root = join(here, "..", "..");

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sources(path);
    return /\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name) ? [path] : [];
  });
}

test("a figure with no reading is drawn as a muted dash with the words kept for assistive tech", () => {
  render(<NoReading hint="No token reading yet" />);
  expect(screen.getByText("—")).toHaveAttribute("aria-hidden", "true");
  expect(screen.getByText("No token reading yet")).toBeVisible();
});

// lib/fleet.ts keeps the text for its plain-string formatters (formatBytes and friends, used in sentences and attributes);
// every component draws a missing reading through NoReading.
test("only primitives.tsx and the lib/fleet.ts formatters name the not-reported text", () => {
  const allowed = new Set([join(root, "lib", "fleet.ts"), join(here, "primitives.tsx")]);
  const offenders = sources(root).filter(
    (file) => !allowed.has(file) && readFileSync(file, "utf8").includes("NOT_REPORTED"),
  );
  expect(offenders).toEqual([]);
});

test("the approximation sign and the est. tag appear exactly for estimated values", () => {
  const { rerender } = render(
    <Estimate basis="estimated">
      <span>42 tok/s</span> <EstimateTag basis="estimated" />
    </Estimate>,
  );
  expect(screen.getByText("≈")).toBeVisible();
  expect(screen.getByText("est.")).toBeVisible();
  rerender(
    <Estimate basis="measured">
      <span>42 tok/s</span> <EstimateTag basis="measured" />
    </Estimate>,
  );
  expect(screen.queryByText("≈")).toBeNull();
  expect(screen.queryByText("est.")).toBeNull();
});

test("an empty list offers its one primary action", async () => {
  const onClick = vi.fn();
  render(
    <EmptyState
      title="No things"
      description="Things are what you make."
      action={{ label: "Make a thing", onClick }}
    />,
  );
  await userEvent.click(screen.getByRole("button", { name: "Make a thing" }));
  expect(onClick).toHaveBeenCalledOnce();
});

test("filters that caused the emptiness offer to be cleared instead", async () => {
  const onClear = vi.fn(),
    onClick = vi.fn();
  render(
    <EmptyState
      title="No things"
      description="d"
      filtered
      onClearFilters={onClear}
      action={{ label: "Make a thing", onClick }}
    />,
  );
  expect(screen.queryByRole("button", { name: "Make a thing" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(onClear).toHaveBeenCalledOnce();
});

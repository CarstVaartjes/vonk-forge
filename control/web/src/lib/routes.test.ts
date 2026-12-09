import type { MouseEvent } from "react";
import { interceptPlainClick, sparkPath, sparkRouteId } from "./routes";

test("a Spark path round-trips its id and other paths name no Spark", () => {
  expect(sparkPath("spk_1/a")).toBe("/sparks/spk_1%2Fa");
  expect(sparkRouteId("/sparks/spk_1%2Fa")).toBe("spk_1/a");
  expect(sparkRouteId("/sparks")).toBeNull();
  expect(sparkRouteId("/sparks/a/b")).toBeNull();
  expect(sparkRouteId("/sparks/%E0%A4%A")).toBeNull();
});

function click(init: Partial<MouseEvent<HTMLAnchorElement>> = {}) {
  let prevented = false;
  const event = {
    defaultPrevented: false,
    button: 0,
    metaKey: false,
    ctrlKey: false,
    shiftKey: false,
    altKey: false,
    preventDefault: () => {
      prevented = true;
    },
    ...init,
  } as MouseEvent<HTMLAnchorElement>;
  return { event, prevented: () => prevented };
}

test("a plain primary click is intercepted", () => {
  const { event, prevented } = click();
  expect(interceptPlainClick(event)).toBe(true);
  expect(prevented()).toBe(true);
});

test.each([
  { metaKey: true },
  { ctrlKey: true },
  { shiftKey: true },
  { altKey: true },
  { button: 1 },
  { defaultPrevented: true },
])("a click with %o keeps the browser default", (init) => {
  const { event, prevented } = click(init);
  expect(interceptPlainClick(event)).toBe(false);
  expect(prevented()).toBe(false);
});

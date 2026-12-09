import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";

interface Fixture {
  name: string;
  path: string;
  media_type: string;
  body: string;
  payload_component: string;
  payload_json: string;
}
const fixtureFile = process.env.VONK_OBSERVATION_TRANSFERS;
const fixtures: Fixture[] = fixtureFile ? JSON.parse(readFileSync(fixtureFile, "utf8")) : [];

test("Chromium installs real complete Python observations with indivisible membership", async ({
  page,
}) => {
  expect(fixtures.map((item) => item.name)).toEqual(["large-indivisible-fleet", "small-fleet"]);
  await page.goto("/");
  for (const item of fixtures) {
    await page.route(
      (url) => url.pathname === item.path,
      (route) => route.fulfill({ status: 200, contentType: item.media_type, body: item.body }),
    );
    const observed = await page.evaluate(async () => {
      const clientPath = "/src/api/client.ts";
      const { ApiClient } = await import(clientPath);
      return new ApiClient().visualFleet();
    });
    expect(observed).toEqual(JSON.parse(item.payload_json));
    if (item.name === "large-indivisible-fleet")
      expect(new TextEncoder().encode(item.payload_json).byteLength).toBeGreaterThan(1048576);
    await page.unroute((url) => url.pathname === item.path);
  }
});

test("Chromium reads a refresh notice, then publishes only the completed transfer", async ({
  page,
}) => {
  const path = "/api/fleet/stream";
  await page.goto("/");
  const recoveryFile = fixtureFile?.replace(
    /observation-transfers\.json$/,
    "sparse-event-recovery.json",
  );
  expect(recoveryFile).toBeDefined();
  const recovery: {
    notice: string;
    repaired_frame: string;
    event_cursor: number;
    path: string;
    media_type: string;
    body: string;
    payload_json: string;
  } = JSON.parse(readFileSync(recoveryFile!, "utf8"));
  await page.route(
    (url) => url.pathname === path,
    (route) =>
      route.fulfill({ status: 200, contentType: "text/event-stream", body: recovery.notice }),
  );
  await page.route(
    (url) => url.pathname === recovery.path,
    (route) =>
      route.fulfill({ status: 200, contentType: recovery.media_type, body: recovery.body }),
  );
  const recovered = await page.evaluate(async () => {
    const modulePath = "/src/api/fleet-event-connection.ts",
      clientPath = "/src/api/client.ts";
    const { readFleetEvents } = await import(modulePath);
    const { ApiClient } = await import(clientPath);
    const values: unknown[] = [];
    await readFleetEvents(
      await fetch("/api/fleet/stream"),
      (event: MessageEvent<string>) => values.push(JSON.parse(event.data)),
      () => undefined,
    );
    // The notice carries no roster. Only the completed transfer may publish it.
    const snapshot = await new ApiClient().visualFleet();
    return { values, snapshot };
  });
  expect(recovered.values).toHaveLength(1);
  expect(recovered.values[0]).toMatchObject({
    event_cursor: recovery.event_cursor,
    reset_reason: "frame-unavailable",
    issue: { reason_code: "fleet.stored_event_payload_unavailable", observed_bytes_at_least: null },
  });
  expect(recovered.snapshot).toEqual(JSON.parse(recovery.payload_json));
  expect(recovered.snapshot.event_cursor).toBe(recovery.event_cursor);
  await page.unroute((url) => url.pathname === path);
  await page.route(
    (url) => url.pathname === path,
    (route) =>
      route.fulfill({
        status: 200,
        contentType: "text/event-stream",
        body: recovery.repaired_frame,
      }),
  );
  const repaired = await page.evaluate(async () => {
    const modulePath = "/src/api/fleet-event-connection.ts";
    const { readFleetEvents } = await import(modulePath);
    const events: { type: string; id: string; data: unknown }[] = [];
    await readFleetEvents(
      await fetch("/api/fleet/stream"),
      (event: MessageEvent<string>) =>
        events.push({
          type: event.type,
          id: event.lastEventId,
          data: JSON.parse(event.data),
        }),
      () => undefined,
    );
    return events;
  });
  expect(repaired).toHaveLength(1);
  expect(repaired[0]).toMatchObject({
    type: "operation-state",
    id: String(recovery.event_cursor),
    data: { change: { fields: { kind: "deploy" } } },
  });
});

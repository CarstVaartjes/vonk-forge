import { readFileSync, writeFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { expectNoSeriousAccessibilityViolations, expectReachableByKeyboard } from "./a11y";

const fixtureFile = process.env.VONK_ARTIFACT_WORKSPACE;

test("Chromium keeps exact job setting tokens from parse to request body", async ({ page }) => {
  await page.goto("/");
  const exported = await page.evaluate(async () => {
    const path = "/src/api/job-numbers.ts";
    const { parseJobJson } = await import(path);
    return JSON.stringify(parseJobJson('{"seed":9007199254740993,"scale":1000.0,"steps":20}'));
  });
  expect(exported).toBe('{"seed":9007199254740993,"scale":1000.0,"steps":20}');
});

test("Chromium recipe setting editor sends the exact wide integer through the real HTTP client", async ({
  page,
  context,
}) => {
  expect(fixtureFile).toBeDefined();
  const source = readFileSync(fixtureFile!, "utf8");
  const routing = JSON.parse(source);
  const requests: string[] = [];
  await context.addCookies([
    {
      name: "__Host-vonk_csrf",
      value: "fixture-csrf",
      domain: "127.0.0.1",
      path: "/",
      secure: true,
    },
  ]);
  await page.route(
    (url) => url.pathname === "/api/artifact-jobs/capabilities",
    (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: routing.capabilities_json,
      }),
  );
  await page.route(
    (url) => url.pathname === `/api/artifact-jobs/contract/run/${routing.run_id}`,
    (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: routing.contract_json,
      }),
  );
  await page.route(
    (url) => url.pathname === "/api/fleet",
    (route) =>
      route.fulfill({
        status: 200,
        contentType: routing.fleet_media_type,
        body: routing.fleet_body,
      }),
  );
  await page.route(
    (url) => url.pathname === `/api/recipe/runs/${routing.run_id}/artifact-jobs`,
    async (route) => {
      if (route.request().method() === "GET") {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: routing.jobs_json,
        });
      } else {
        requests.push(route.request().postData()!);
        expect(route.request().headers()["x-csrf-token"]).toBe("fixture-csrf");
        expect(route.request().headers()["x-request-id"]).toMatch(/^[0-9a-f-]{36}$/);
        await route.fulfill({
          status: routing.refusal.status,
          contentType: routing.refusal.media_type,
          body: routing.refusal.body,
        });
      }
    },
  );
  await page.goto("/");
  await page.evaluate(async (source) => {
    const path = "/e2e/artifact-workspace-mount.tsx";
    const { mountArtifactWorkspace } = await import(path);
    const fixture = JSON.parse(source);
    await mountArtifactWorkspace(
      fixture.definition_json,
      fixture.revision_id,
      fixture.content_sha256,
    );
  }, source);
  const seed = page.getByRole("textbox", { name: "Seed", exact: true });
  await expect(seed).toHaveValue("9007199254740993");
  await seed.fill("9007199254740995");
  await expect(seed).toHaveValue("9007199254740995");
  await page.getByRole("button", { name: "Submit artifact job" }).click();
  await expect.poll(() => requests.length).toBeGreaterThan(0);
  const [request = ""] = requests;
  expect(request).toContain('"seed":9007199254740995');
  expect(request).not.toContain('"seed":9007199254740996');
  writeFileSync(fixtureFile!.replace(/[^/]+$/, "artifact-workspace-request.json"), request);
  // The job form passes the same accessibility check and is reachable by keyboard.
  await expectNoSeriousAccessibilityViolations(page);
  await page.locator("body").click({ position: { x: 0, y: 0 } });
  await expectReachableByKeyboard(page, seed);
});

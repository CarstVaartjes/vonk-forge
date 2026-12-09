import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import { App } from "../../app";
import type { ControlApi, Metric, MetricRange } from "../../api/types";
import { AppShell, ThemeToggle } from "./app-shell";
import { StatusPill } from "./primitives";
import { FleetIcon } from "./icons";

const apiFixture = {
  metricsCatalogue: async () => [],
  metricsSeries: async (metric: Metric, range: MetricRange) => ({
    metric,
    spec: {
      metric,
      title: "",
      unit: "count",
      scope: "node",
      basis: "measured",
      source: "spark",
      summary_total: false,
      fleet_sum: false,
      hint: "",
    },
    range,
    start: 0,
    end: 1,
    step_seconds: 15,
    series: [],
  }),
  jobs: async () => ({ jobs: [], next_cursor: null, total: 0 }),
  operations: async () => ({ operations: [], next_cursor: null, total: 0 }),
  fleetEvents: () => {
    const events = new EventTarget();
    return {
      url: "/api/fleet/stream",
      close: () => undefined,
      addEventListener: events.addEventListener.bind(events),
      removeEventListener: events.removeEventListener.bind(events),
    };
  },
  visualFleet: async () => ({
    event_cursor: 0,
    generated_at: "2026-08-15T12:00:00Z",
    authority_revision: "a".repeat(64),
    nodes: [],
  }),
} as unknown as ControlApi;

afterEach(() => {
  history.replaceState(null, "", "/");
  localStorage.clear();
  sessionStorage.clear();
});

test("provides browser-equivalent local storage semantics", () => {
  // Break caught: a jsdom/Node boundary removes localStorage, so afterEach
  // aborts before Testing Library can remove the previously rendered page.
  localStorage.clear();
  expect(localStorage.length).toBe(0);
  expect(localStorage.getItem("missing")).toBeNull();

  localStorage.setItem(7 as unknown as string, false as unknown as string);
  localStorage.setItem("answer", "41");
  localStorage.setItem("answer", "42");

  expect(localStorage.length).toBe(2);
  expect(localStorage.key(0)).toBe("7");
  expect(localStorage.getItem("7")).toBe("false");
  expect(localStorage.getItem("answer")).toBe("42");

  localStorage.removeItem(7 as unknown as string);
  expect(localStorage.getItem("7")).toBeNull();
  expect(localStorage.length).toBe(1);

  localStorage.clear();
  expect(localStorage.length).toBe(0);
  expect(localStorage.key(0)).toBeNull();
});

test("shows Overview, Workloads, Library and Activity as the primary views", () => {
  render(
    <AppShell activeRoute="overview" onNavigate={() => undefined}>
      {null}
    </AppShell>,
  );
  expect(screen.getByRole("link", { name: "Overview" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Library" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Activity" })).toBeVisible();
  expect(screen.getByText("Controller")).toBeVisible();
  expect(screen.queryByText("Agents")).not.toBeInTheDocument();
  expect(screen.queryByText("Catalog")).not.toBeInTheDocument();
  expect(screen.queryByText("Packages")).not.toBeInTheDocument();
  expect(screen.queryByText("Deployments")).not.toBeInTheDocument();
  expect(screen.queryByText("Updates")).not.toBeInTheDocument();
  expect(screen.queryByText("Jobs")).not.toBeInTheDocument();
});

test("keeps the focused workspace routes directly reachable in the compact header", () => {
  const { container } = render(
    <AppShell activeRoute="overview" onNavigate={() => undefined}>
      {null}
    </AppShell>,
  );

  expect(screen.getByRole("link", { name: "Overview" })).toHaveAttribute("aria-current", "page");
  const library = screen.getByRole("link", { name: "Library" });
  expect(library).toHaveAttribute("href", "/library");
  expect(library).toBeVisible();

  const primary = screen.getByRole("navigation", { name: "Primary" });
  const routes = new Map([
    ["Overview", "/overview"],
    ["Workloads", "/workloads"],
    ["Library", "/library"],
  ]);
  for (const [name, href] of routes) {
    expect(within(primary).getByRole("link", { name })).toHaveAttribute("href", href);
  }
  for (const name of [
    "Agents",
    "Catalog",
    "Packages",
    "Deployments",
    "Updates",
    "Jobs",
    "Audit",
    "Profiles",
    "Models",
  ]) {
    expect(within(primary).queryByRole("link", { name })).not.toBeInTheDocument();
  }
  for (const icon of container.querySelectorAll("svg")) {
    expect(icon).toHaveAttribute("aria-hidden", "true");
  }
});

test("renders a focused recovery page for unsupported URLs", async () => {
  render(<App api={apiFixture} />);
  const user = userEvent.setup();

  await user.click(screen.getByRole("link", { name: "Library" }));

  expect(await screen.findByRole("heading", { name: "Library" })).toBeVisible();
  expect(location.pathname).toBe("/library");
  expect(screen.getByRole("link", { name: "Library" })).toHaveAttribute("aria-current", "page");

  act(() => {
    history.pushState(null, "", "/unsupported-route");
    dispatchEvent(new PopStateEvent("popstate"));
  });
  const notFound = await screen.findByRole("heading", { name: "Page not found" });
  await waitFor(() => expect(notFound).toHaveFocus());
  expect(screen.getByRole("link", { name: "Go to Overview" })).toHaveAttribute("href", "/overview");
  expect(screen.getByRole("link", { name: "Go to Library" })).toHaveAttribute("href", "/library");
  expect(document.title).toBe("Page not found · Vonk Forge");
  expect(screen.getByRole("link", { name: "Overview" })).not.toHaveAttribute("aria-current");
  expect(screen.getByRole("link", { name: "Library" })).not.toHaveAttribute("aria-current");
  expect(location.pathname).toBe("/unsupported-route");

  await user.click(screen.getByRole("link", { name: "Go to Overview" }));
  expect(await screen.findByRole("heading", { name: "Overview" })).toBeVisible();
  expect(document.title).toBe("Overview · Vonk Forge");
});

test("supports Activity as a primary route", async () => {
  history.replaceState(null, "", "/activity");
  render(<App api={apiFixture} />);

  expect(await screen.findByRole("heading", { name: "Activity" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Activity" })).toHaveAttribute("aria-current", "page");
  expect(location.pathname).toBe("/activity");
});

test("moves focus to main content after route activation", async () => {
  render(<App api={apiFixture} />);
  const user = userEvent.setup();
  const library = screen.getByRole("link", { name: "Library" });

  library.focus();
  expect(library).toHaveFocus();
  await user.click(library);

  const heading = await screen.findByRole("heading", { name: "Library" });
  await waitFor(() => expect(heading).toHaveFocus());
});

test("keeps administrative actions behind the account menu", async () => {
  const user = userEvent.setup();
  render(
    <AppShell
      activeRoute="overview"
      onNavigate={() => undefined}
      operator={{
        subject: "admin@example.test",
        operatorRole: "Administrator",
        loggingOut: false,
        logoutError: "",
        onDownloadCliToken: vi.fn(async () => ({ expires_at: "" })),
        onLogout: vi.fn(),
      }}
    >
      {null}
    </AppShell>,
  );

  await user.click(screen.getByRole("button", { name: /admin@example.test/i }));
  const actions = screen.getByRole("group", { name: "Operator actions" });
  expect(within(actions).queryByRole("link", { name: /activity/i })).toBeNull();
  expect(
    within(screen.getByRole("navigation", { name: "Primary" })).getByRole("link", {
      name: "Activity",
    }),
  ).toHaveAttribute("href", "/activity");
  expect(within(actions).getByRole("link", { name: "API keys" })).toHaveAttribute("href", "/keys");
  expect(
    within(screen.getByRole("navigation", { name: "Primary" })).queryByRole("link", {
      name: /keys/i,
    }),
  ).toBeNull();
});

test("renders the reusable status component", () => {
  render(<StatusPill tone="ok">Ready</StatusPill>);

  expect(screen.getByText("Ready")).toBeVisible();
});

test("decorative icons cannot be exposed by caller prop overrides", () => {
  const { container } = render(<FleetIcon aria-hidden={false} focusable="true" />);
  const icon = container.querySelector("svg");

  expect(icon).toHaveAttribute("aria-hidden", "true");
  expect(icon).toHaveAttribute("focusable", "false");
});

test("makes shell routes visibly and keyboard disabled while navigation is locked", async () => {
  const onNavigate = vi.fn();
  const user = userEvent.setup();
  render(
    <AppShell activeRoute="library" navigationLocked onNavigate={onNavigate}>
      {null}
    </AppShell>,
  );

  for (const name of ["Overview", "Workloads", "Library", "Activity"]) {
    const link = screen.getByRole("link", { name });
    expect(link).toHaveAttribute("aria-disabled", "true");
    expect(link).toHaveAttribute("tabindex", "-1");
  }

  await user.click(screen.getByRole("link", { name: "Overview" }));
  expect(onNavigate).not.toHaveBeenCalled();
});

test("the header shows the live state as a word, and nothing when unknown", () => {
  const props = { onNavigate: () => undefined, activeRoute: "overview" as const };
  const { rerender } = render(<AppShell {...props}>content</AppShell>);
  expect(screen.queryByText("live")).toBeNull();
  rerender(
    <AppShell {...props} live="delayed">
      content
    </AppShell>,
  );
  expect(screen.getByText("delayed")).toBeVisible();
});

test("the top-left brand links to the Overview", () => {
  const onNavigate = vi.fn((event: { preventDefault(): void }) => event.preventDefault());
  render(
    <AppShell activeRoute="library" onNavigate={onNavigate}>
      {null}
    </AppShell>,
  );
  const brand = screen.getByRole("link", { name: "Vonk Forge Controller, Overview" });
  expect(brand).toHaveAttribute("href", "/overview");
  brand.click();
  expect(onNavigate).toHaveBeenCalledWith(expect.anything(), "overview");
});

test("the theme toggle switches the theme and names the next one", async () => {
  delete document.documentElement.dataset.theme;
  render(<ThemeToggle />);
  await userEvent.click(screen.getByRole("button", { name: "Theme: dark. Switch to light" }));
  expect(document.documentElement.dataset.theme).toBe("light");
  expect(screen.getByRole("button", { name: "Theme: light. Switch to dark" })).toBeVisible();
});

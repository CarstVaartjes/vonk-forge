import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, vi } from "vitest";
import { ApiError } from "../api/errors";
import type { ControlApi, OperationDetail } from "../api/types";
import {
  LIFECYCLE_STATES,
  LIVE_LIFECYCLE_STATES,
  LifecycleState,
  TERMINAL_LIFECYCLE_STATES,
} from "../api/vocabulary.generated";
import { ActivityPage } from "./activity";
import { unsuccessfulCount } from "./activity-records";
import { activityStatus, operationEnded, stateUpdatesItself } from "./activity-status";

const NOW = new Date("2026-08-15T12:00:00Z");
const REQUEST_ID = "f6e73ce3-3329-4ff4-b086-d8f87c879ce9";
const TARGET_ID = `spk_${"1".repeat(32)}`;
const TECHNICAL_TARGET_ID = `spk_${"2".repeat(32)}`;

const visualFleet = {
  generated_at: "2026-08-15T12:00:00Z",
  authority_revision: "a".repeat(64),
  event_cursor: 1,
  nodes: [
    {
      id: TARGET_ID,
      display_name: "Mia Lab Spark",
      hostname: "spark-a",
      lifecycle: "ready",
      labels: {},
      connection: {},
      installed: [],
      loaded: [],
      inventory: null,
      reservations: {},
      telemetry: null,
      warnings: [],
    },
    {
      id: TECHNICAL_TARGET_ID,
      display_name: TECHNICAL_TARGET_ID,
      hostname: `${TECHNICAL_TARGET_ID}.local`,
      lifecycle: "ready",
      labels: {},
      connection: {},
      installed: [],
      loaded: [],
      inventory: null,
      reservations: {},
      telemetry: null,
      warnings: [],
    },
  ],
};

const noOperations = () =>
  vi.fn().mockResolvedValue({ operations: [], total: 0, next_cursor: null });

function recordedOperations(): OperationDetail[] {
  const quiet = {
    failure: null,
    recovery: { actions: ["inspect" as const], uncertain: false },
    progress: null,
  };
  return [
    canonicalOperation({
      ...quiet,
      id: REQUEST_ID,
      kind: "recipe.start",
      state: "succeeded",
      summary: "Recipe start finished",
      node_ids: [TARGET_ID, TECHNICAL_TARGET_ID],
      created_at: "2026-08-15T11:59:00Z",
    }),
    canonicalOperation({
      ...quiet,
      id: "operation-rejected",
      kind: "agent.enrollment",
      state: "failed",
      summary: "Agent enrollment failed",
      node_ids: ["missing-object"],
      created_at: "2026-08-15T11:30:00Z",
    }),
    canonicalOperation({
      ...quiet,
      id: "operation-review",
      kind: "agent.enrollment",
      state: "uncertain",
      summary: "Agent enrollment uncertain",
      node_ids: [],
      created_at: "2026-08-15T11:00:00Z",
    }),
  ];
}

// Standalone jobs (agent upgrades and the like) are listed as operations with a "job:" id.
function jobActivity(
  id: string,
  kind: string,
  state: string,
  summary: string,
  createdAt: string,
): OperationDetail {
  return canonicalOperation({
    id: `job:${id}`,
    kind,
    state,
    summary,
    created_at: createdAt,
    node_ids: [],
    failure: null,
    progress: null,
    recovery: { actions: ["inspect"], uncertain: false },
  });
}

function operationsOf(...operations: OperationDetail[]) {
  return vi.fn().mockResolvedValue({ operations, total: operations.length, next_cursor: null });
}

function api(
  loadJob = vi.fn().mockResolvedValue({
    id: "operation-1",
    kind: "recipe-install",
    state: "running",
    authority_revision: "a".repeat(64),
    targets: [TARGET_ID],
    target_next_cursor: null,
    target_total: 1,
    current_attempt: 1,
    status_reason: null,
    operations: [],
    operation_next_cursor: null,
    operation_total: 1,
    progress: { completed: 0, failed: 0, running: 1, total: 1 },
  }),
  resumeJob = vi.fn().mockResolvedValue({ id: "operation-1", state: "queued" }),
  loadOperations = operationsOf(
    ...recordedOperations(),
    jobActivity(
      "operation-1",
      "recipe-install",
      "running",
      "Recipe install running",
      "2026-08-15T11:58:00Z",
    ),
  ),
): Pick<ControlApi, "job" | "resumeJob" | "visualFleet" | "operations" | "operation"> {
  return {
    operations: loadOperations,
    operation: vi.fn(),
    job: loadJob,
    resumeJob,
    visualFleet: vi.fn().mockResolvedValue(visualFleet),
  } as unknown as Pick<
    ControlApi,
    "job" | "resumeJob" | "visualFleet" | "operations" | "operation"
  >;
}

afterEach(() => {
  localStorage.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

test("uses honest status labels for active and operator-blocked operations", () => {
  const base = { request_id: "operation", actor: "Vonk Forge", targets: [] };
  expect(activityStatus({ ...base, action: "operation.reconcile.planned" })).toBe("in_progress");
  expect(activityStatus({ ...base, action: "operation.reconcile.waiting" })).toBe("in_progress");
  expect(activityStatus({ ...base, action: "operation.reconcile.waiting-for-operator" })).toBe(
    "unknown",
  );
  expect(activityStatus({ ...base, action: "operation.reconcile.needs-operator" })).toBe(
    "attention",
  );
  expect(activityStatus({ ...base, action: "operation.reconcile.backoff" })).toBe("in_progress");
  expect(activityStatus({ ...base, action: "operation.reconcile.failed" })).toBe("unsuccessful");
  expect(activityStatus({ ...base, action: "operation.reconcile.expired" })).toBe("unsuccessful");
  expect(activityStatus({ ...base, action: "operation.reconcile.succeeded" })).toBe("recorded");
  expect(activityStatus({ ...base, action: "operation.reconcile.superseded" })).toBe("recorded");
  expect(activityStatus({ ...base, action: "operation.reconcile.future-state" })).toBe("unknown");
  // An operator's own cancel is neither a failure nor a reason to look: it is counted apart.
  expect(activityStatus({ ...base, action: "operation.reconcile.cancelled" })).toBe("called_off");
  expect(operationEnded("cancelled")).toBe(true);
  for (const state of LIVE_LIFECYCLE_STATES) {
    expect(stateUpdatesItself(state)).toBe(state !== LifecycleState.NEEDS_OPERATOR);
  }
  for (const state of TERMINAL_LIFECYCLE_STATES) {
    expect(stateUpdatesItself(state)).toBe(false);
  }
  const at = "2026-08-15T11:58:00Z";
  expect(
    unsuccessfulCount(
      [
        jobActivity("a", "profile-load", "cancelled", "Profile load cancelled", at),
        jobActivity("b", "profile-load", "failed", "Profile load failed", at),
      ],
      new Map(),
    ),
  ).toBe(1);
});

test("renders friendly timeline labels, honest time metadata, and hidden copyable identifiers", async () => {
  const user = userEvent.setup();
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  render(<ActivityPage api={api()} now={NOW} />);

  expect(await screen.findByRole("heading", { name: /Recipe start finished$/ })).toBeVisible();
  expect(screen.getByRole("heading", { name: /Recipe install running$/ })).toBeVisible();
  expect(screen.getAllByText("In progress").length).toBeGreaterThan(0);
  expect(screen.getByText(/Agent enrollment uncertain$/)).toBeVisible();
  expect(screen.getAllByText("Unsuccessful").length).toBeGreaterThan(0);
  const timestamp = screen.getByText(/1 minute ago/i).closest("time");
  expect(timestamp).toHaveAttribute("datetime", "2026-08-15T11:59:00Z");
  expect(timestamp).toHaveAttribute("title");
  expect(screen.getAllByText(/Mia Lab Spark/).length).toBeGreaterThan(0);
  expect(screen.getAllByText(/Unnamed Spark/).length).toBeGreaterThan(0);
  expect(screen.getByText("1 historical target")).toBeVisible();
  expect(screen.queryByText("Unavailable object")).not.toBeInTheDocument();

  const hiddenId = screen.getByText(REQUEST_ID);
  expect(hiddenId).not.toBeVisible();
  expect(screen.getByText(TECHNICAL_TARGET_ID)).not.toBeVisible();
  const firstEvent = screen
    .getByRole("heading", { name: /Recipe start finished$/ })
    .closest("article")!;
  await user.click(within(firstEvent).getByText("Technical details"));
  expect(hiddenId).toBeVisible();
  expect(screen.getByText(TARGET_ID)).toBeVisible();
  await user.click(within(firstEvent).getByRole("button", { name: "Copy operation id" }));
  expect(writeText).toHaveBeenCalledWith(REQUEST_ID);
  expect(
    await within(firstEvent).findByRole("button", { name: "Copied operation id" }),
  ).toHaveTextContent("Copied");
  expect(within(firstEvent).getByText("Operation ID copied")).toBeInTheDocument();
});

test("keeps summaries in sync with filters and offers a recoverable empty state", async () => {
  const user = userEvent.setup();
  render(<ActivityPage api={api()} now={NOW} />);
  await screen.findByRole("heading", { name: /Recipe start finished$/ });

  const loadedSummary = screen.getByRole("region", { name: "Loaded activity summary" });
  expect(loadedSummary).toHaveTextContent("Summary of 4 loaded events");
  expect(loadedSummary).toHaveTextContent(
    "Recorded1In progress1Needs review1Unsuccessful1Cancelled0Unknown state0",
  );

  await user.selectOptions(screen.getByLabelText("Status"), "unsuccessful");
  expect(screen.queryByRole("heading", { name: /Recipe start finished$/ })).not.toBeInTheDocument();
  expect(screen.getByRole("heading", { name: /Agent enrollment failed$/ })).toBeVisible();
  const statusSummary = screen.getByRole("region", { name: "Matching activity summary" });
  expect(statusSummary).toHaveTextContent("Summary of 1 matching event from 4 loaded");
  expect(statusSummary).toHaveTextContent(
    "Recorded0In progress0Needs review0Unsuccessful1Cancelled0Unknown state0",
  );

  await user.selectOptions(screen.getByLabelText("Status"), "attention");
  expect(screen.getByRole("heading", { name: /Agent enrollment uncertain$/ })).toBeVisible();
  expect(
    screen.queryByRole("heading", { name: /Agent enrollment failed$/ }),
  ).not.toBeInTheDocument();

  await user.type(screen.getByRole("searchbox", { name: "Search activity" }), "no such activity");
  const emptyState = screen.getByText("No results match these filters").closest("section")!;
  expect(emptyState).toBeVisible();
  expect(screen.getByRole("region", { name: "Matching activity summary" })).toHaveTextContent(
    "Recorded0In progress0Needs review0Unsuccessful0Cancelled0Unknown state0",
  );
  await user.click(within(emptyState).getByRole("button", { name: "Clear filters" }));
  expect(screen.getByRole("heading", { name: /Recipe start finished$/ })).toBeVisible();

  await user.type(screen.getByRole("searchbox", { name: "Search activity" }), "Mia Lab Spark");
  expect(screen.getByRole("heading", { name: /Recipe start finished$/ })).toBeVisible();
  expect(
    screen.queryByRole("heading", { name: /Agent enrollment failed$/ }),
  ).not.toBeInTheDocument();
});

test("keeps the timeline chronological unless attention-first sorting is selected", async () => {
  const loadOperations = operationsOf(
    ...recordedOperations(),
    jobActivity(
      "operation-unknown",
      "recipe-install",
      "future-state",
      "Recipe install future state",
      "2026-08-15T12:01:00Z",
    ),
    jobActivity(
      "operation-recorded",
      "recipe-install",
      "succeeded",
      "Recipe install finished",
      "2026-08-15T12:02:00Z",
    ),
  );
  const user = userEvent.setup();
  render(<ActivityPage api={api(undefined, undefined, loadOperations)} now={NOW} />);

  const timeline = await screen.findByRole("list", { name: "Activity timeline" });
  expect(
    within(timeline)
      .getAllByRole("heading")
      .slice(0, 2)
      .map((heading) => heading.textContent),
  ).toEqual(["Recipe install finished", "Recipe install future state"]);
  const unknownEvent = screen
    .getByRole("heading", { name: /Recipe install future state$/ })
    .closest("article")!;
  expect(within(unknownEvent).getByText("Unknown state")).toHaveClass("status-pill-neutral");

  await user.selectOptions(screen.getByLabelText("Sort"), "attention");
  expect(
    within(timeline)
      .getAllByRole("heading")
      .slice(0, 2)
      .map((heading) => heading.textContent),
  ).toEqual(["Agent enrollment uncertain", "1 historical target · Agent enrollment failed"]);
});

test("switches to the responsive table view and persists that preference", async () => {
  const user = userEvent.setup();
  const first = render(<ActivityPage api={api()} now={NOW} />);
  await screen.findByRole("heading", { name: /Recipe start finished$/ });

  await user.click(screen.getByRole("button", { name: "Table" }));
  expect(screen.getByRole("button", { name: "Table" })).toHaveAttribute("aria-pressed", "true");
  expect(
    screen.getByRole("table", { name: "Recorded operator and system activity" }),
  ).toBeVisible();
  expect(localStorage.getItem("vonk.activity.view")).toBe("table");

  first.unmount();
  render(<ActivityPage api={api()} now={NOW} />);
  expect(
    await screen.findByRole("table", { name: "Recorded operator and system activity" }),
  ).toBeVisible();
});

test("loads truthful operation progress and resumes only an operator-waiting job", async () => {
  const waiting = {
    id: "operation-1",
    kind: "recipe-install",
    state: "needs-operator",
    authority_revision: "a".repeat(64),
    targets: [TARGET_ID],
    target_next_cursor: null,
    target_total: 1,
    current_attempt: 2,
    status_reason: "inspect worker logs",
    operations: [
      {
        id: "step-1",
        node_id: TARGET_ID,
        kind: "distribute",
        state: "failed",
        attempt: 2,
        progress: { phase: "verify" },
        updated_at: "2026-08-15T11:59:30Z",
      },
    ],
    operation_next_cursor: null,
    operation_total: 1,
    progress: { completed: 0, failed: 1, running: 0, total: 1 },
  };
  const queued = {
    ...waiting,
    state: "queued",
    summary: "Recipe install queued",
    status_reason: null,
    progress: { completed: 0, failed: 0, running: 1, total: 1 },
  };
  const loadJob = vi.fn().mockResolvedValueOnce(waiting).mockResolvedValueOnce(queued);
  const resumeJob = vi.fn().mockResolvedValue({ id: "operation-1", state: "queued" });
  const user = userEvent.setup();
  render(<ActivityPage api={api(loadJob, resumeJob)} now={NOW} />);

  await screen.findByRole("heading", { name: /Recipe install running$/ });
  await user.click(screen.getByText("View operation progress"));

  expect(await screen.findByText("inspect worker logs")).toBeVisible();
  expect(screen.getByRole("region", { name: "Operation progress" })).toHaveTextContent("Failed1");
  expect(
    screen.getAllByText("Mia Lab Spark").some((element) => element.closest(".activity-job-body")),
  ).toBe(true);
  expect(screen.getByRole("progressbar")).toBeVisible();
  expect(screen.getByRole("button", { name: "Resume operation" })).toBeVisible();
  expect(screen.queryByText("step-1")).not.toBeInTheDocument();
  await user.click(screen.getByText("Operation identifiers"));
  expect(screen.queryByText("Reconciliation ID")).not.toBeInTheDocument();

  await user.click(screen.getByRole("button", { name: "Resume operation" }));
  await waitFor(() => expect(resumeJob).toHaveBeenCalledWith("operation-1"));
  expect(await screen.findByText("Operation resumed and current details reloaded.")).toBeVisible();
  expect(screen.getByRole("heading", { name: /Recipe install queued$/ })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Resume operation" })).not.toBeInTheDocument();
  expect(loadJob).toHaveBeenCalledTimes(2);
});

test("explains an upgrade failure without guessing its missing failure stage", async () => {
  const expectedBinary = "b".repeat(64);
  const expectedBuild = `sha256:${"c".repeat(64)}`;
  const oldBinary = "d".repeat(64);
  const oldBuild = `sha256:${"e".repeat(64)}`;
  const nextAction =
    "Keep the rollout paused and inspect the Spark package-helper and dpkg recovery state before resuming. When ready, Resume queues the retry behind a new safety delay; it does not dispatch immediately. Do not advance to another Spark until this Spark reports the exact target identity.";
  const loadOperations = operationsOf(
    jobActivity(
      "upgrade-1",
      "agent-upgrade",
      "needs-operator",
      "Agent upgrade waiting for operator",
      "2026-08-15T11:58:00Z",
    ),
  );
  const loadJob = vi.fn().mockResolvedValue({
    id: "upgrade-1",
    kind: "agent-upgrade",
    state: "needs-operator",
    authority_revision: "a".repeat(64),
    targets: [TARGET_ID],
    target_next_cursor: null,
    target_total: 1,
    current_attempt: 1,
    status_reason: "The exact target identity was not proven.",
    operations: [
      {
        id: "upgrade-step",
        node_id: TARGET_ID,
        kind: "agent.upgrade.v1",
        state: "needs-operator",
        attempt: 2,
        progress: null,
        updated_at: "2026-08-15T11:59:30Z",
      },
    ],
    operation_next_cursor: null,
    operation_total: 1,
    progress: { completed: 0, failed: 0, running: 0, total: 1 },
    agent_upgrade_diagnostics: {
      expected_identity: {
        version: "0.1.0~dev.350+g15f9faf7c5bf",
        binary_digest: expectedBinary,
        build_digest: expectedBuild,
      },
      targets: [
        {
          node_id: TARGET_ID,
          state: "needs-operator",
          attempts: 2,
          target_proven: false,
          observed_identity: { version: "0.1.0", binary_digest: oldBinary, build_digest: oldBuild },
          raw_reason: "agent upgrade request is invalid",
          retry_not_before: null,
          retry_queued: false,
        },
      ],
      failure_details_unavailable: true,
      next_action: nextAction,
      operator_summary: "The exact target identity was not proven.",
    },
  });
  const user = userEvent.setup();
  render(<ActivityPage api={api(loadJob, undefined, loadOperations)} now={NOW} />);

  await screen.findByRole("heading", { name: /Agent upgrade waiting for operator$/ });
  await user.click(screen.getByText("View operation progress"));

  const diagnosis = await screen.findByRole("region", { name: "Agent upgrade diagnosis" });
  expect(diagnosis).toHaveTextContent("0.1.0~dev.350+g15f9faf7c5bf");
  expect(diagnosis).toHaveTextContent("2 install attempts · exact target not reported");
  expect(diagnosis).toHaveTextContent("Observed version0.1.0");
  expect(diagnosis).toHaveTextContent("Helper did not report the failed stage");
  expect(diagnosis).toHaveTextContent("does not prove that authorization or download failed");
  expect(within(diagnosis).queryByText("Retry not before")).not.toBeInTheDocument();
  expect(screen.getByText(nextAction)).toBeVisible();
  const queueRetry = screen.getByRole("button", { name: "Queue retry after inspection" });
  expect(queueRetry).toBeVisible();
  expect(screen.queryByText("Current attempt")).not.toBeInTheDocument();
  expect(screen.getByText("agent upgrade request is invalid")).not.toBeVisible();
  await user.click(within(diagnosis).getByText("Raw helper evidence"));
  expect(screen.getByText("agent upgrade request is invalid")).toBeVisible();
  await user.click(queueRetry);
  expect(
    await screen.findByText("Retry queued. It will not dispatch before the reported retry time."),
  ).toBeVisible();
});

test("polls a safety-delayed helper retry and shows specific recovery guidance", async () => {
  let intervalCallback: (() => Promise<unknown>) | undefined;
  const realSetInterval = window.setInterval.bind(window);
  vi.spyOn(window, "setInterval").mockImplementation((handler, timeout) => {
    if (timeout === 5_000) {
      intervalCallback = handler as () => Promise<unknown>;
      return 1 as unknown as NodeJS.Timeout;
    }
    return realSetInterval(handler, timeout) as unknown as NodeJS.Timeout;
  });
  const nextAction =
    "Wait for the controller-managed retry behind its safety delay; it will not dispatch before the reported retry time. Do not manually resume the rollout again.";
  const detail = {
    id: "upgrade-1",
    kind: "agent-upgrade",
    state: "needs-operator",
    authority_revision: "a".repeat(64),
    targets: [TARGET_ID],
    target_next_cursor: null,
    target_total: 1,
    current_attempt: 1,
    status_reason: "agent upgrade helper is unavailable",
    operations: [
      {
        id: "upgrade-step",
        node_id: TARGET_ID,
        kind: "agent.upgrade.v1",
        state: "needs-operator",
        attempt: 2,
        progress: null,
        updated_at: "2026-08-15T11:59:30Z",
      },
    ],
    operation_next_cursor: null,
    operation_total: 1,
    progress: { completed: 0, failed: 0, running: 0, total: 1 },
    agent_upgrade_diagnostics: {
      expected_identity: {
        version: "0.1.0~dev.350+g15f9faf7c5bf",
        binary_digest: "b".repeat(64),
        build_digest: `sha256:${"c".repeat(64)}`,
      },
      targets: [
        {
          node_id: TARGET_ID,
          state: "needs-operator",
          attempts: 2,
          target_proven: false,
          observed_identity: {
            version: "0.1.0",
            binary_digest: "d".repeat(64),
            build_digest: `sha256:${"e".repeat(64)}`,
          },
          raw_reason: "agent upgrade helper is unavailable",
          retry_not_before: "2026-08-15T12:04:00Z",
          retry_queued: true,
        },
      ],
      failure_details_unavailable: false,
      next_action: nextAction,
      operator_summary: null,
    },
  };
  const loadJob = vi.fn().mockResolvedValue(detail);
  const loadOperations = operationsOf(
    jobActivity(
      "upgrade-1",
      "agent-upgrade",
      "needs-operator",
      "Agent upgrade waiting for operator",
      "2026-08-15T11:58:00Z",
    ),
  );
  const user = userEvent.setup();
  render(<ActivityPage api={api(loadJob, undefined, loadOperations)} now={NOW} />);

  await screen.findByRole("heading", { name: /Agent upgrade waiting for operator$/ });
  await user.click(screen.getByText("View operation progress"));
  expect(await screen.findByText("Retry queued behind safety delay")).toBeVisible();
  expect(screen.getByText(nextAction)).toBeVisible();
  expect(screen.getByText("Controller retry not before")).toBeVisible();
  expect(screen.getByText("Updates automatically while this operation is active.")).toBeVisible();
  expect(
    screen.queryByRole("button", { name: "Queue retry after inspection" }),
  ).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Refresh details" })).toBeNull();
  expect(intervalCallback).toBeDefined();
  await act(async () => {
    await intervalCallback?.();
  });
  await waitFor(() => expect(loadJob).toHaveBeenCalledTimes(2));
});

test("refreshes an automatic wait at its bounded observation interval", async () => {
  let intervalCallback: (() => Promise<unknown>) | undefined;
  vi.spyOn(window, "setInterval").mockImplementation((handler, timeout) => {
    if (timeout === 60_000) intervalCallback = handler as () => Promise<unknown>;
    return 1 as unknown as NodeJS.Timeout;
  });
  const detail = {
    id: "operation-1",
    kind: "recipe-run-switch",
    state: "waiting",
    authority_revision: "a".repeat(64),
    targets: [TARGET_ID],
    target_next_cursor: null,
    target_total: 1,
    current_attempt: 1,
    status_reason:
      "Exact run and route remain unresolved; next observation at 2026-08-15T12:01:00+00:00",
    operations: [],
    operation_next_cursor: null,
    operation_total: 0,
    progress: { completed: 0, failed: 0, running: 0, total: 1 },
  };
  const recovered = {
    ...detail,
    state: "succeeded",
    status_reason: null,
    progress: { completed: 1, failed: 0, running: 0, total: 1 },
  };
  const loadJob = vi.fn().mockResolvedValueOnce(detail).mockResolvedValue(recovered);
  const loadOperations = operationsOf(
    jobActivity(
      "operation-1",
      "recipe-run-switch",
      "waiting",
      "Recipe run switch waiting",
      "2026-08-15T11:59:00Z",
    ),
  );
  const user = userEvent.setup();
  render(<ActivityPage api={api(loadJob, undefined, loadOperations)} now={NOW} />);

  expect(await screen.findByRole("heading", { name: /Recipe run switch waiting$/ })).toBeVisible();
  await user.click(screen.getByText("View operation progress"));
  expect(
    await screen.findByText(
      "Exact run and route remain unresolved; next observation at 2026-08-15T12:01:00+00:00",
    ),
  ).toBeVisible();
  expect(
    screen.getByText(
      "The Controller rechecks automatically; this view refreshes about once a minute.",
    ),
  ).toBeVisible();
  expect(window.setInterval).toHaveBeenCalledWith(expect.any(Function), 60_000);
  expect(window.setInterval).not.toHaveBeenCalledWith(expect.any(Function), 5_000);
  expect(intervalCallback).toBeDefined();
  await act(async () => {
    await intervalCallback?.();
  });
  expect(await screen.findByText("Completed")).toBeVisible();
});

test("shows a retryable operation-detail failure without offering resume", async () => {
  const loadJob = vi
    .fn()
    .mockRejectedValueOnce(new Error("operation projection unavailable"))
    .mockResolvedValueOnce({
      id: "operation-1",
      kind: "recipe-install",
      state: "failed",
      authority_revision: "a".repeat(64),
      targets: [],
      target_next_cursor: null,
      target_total: 0,
      current_attempt: 1,
      status_reason: "worker exited",
      operations: [],
      operation_next_cursor: null,
      operation_total: 0,
      progress: { completed: 0, failed: 0, running: 0, total: 0 },
    });
  const user = userEvent.setup();
  render(<ActivityPage api={api(loadJob)} now={NOW} />);

  await screen.findByRole("heading", { name: /Recipe install running$/ });
  await user.click(screen.getByText("View operation progress"));
  expect(await screen.findByRole("alert")).toHaveTextContent("operation projection unavailable");
  expect(screen.queryByRole("button", { name: "Resume operation" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("worker exited")).toBeVisible();
  expect(loadJob).toHaveBeenCalledTimes(2);
});

test("shows a retryable error when activity fails to load", async () => {
  let calls = 0;
  const loadOperations = vi.fn().mockImplementation(async () => {
    calls += 1;
    if (calls === 1) throw new Error("operation projection unavailable");
    return { operations: [], total: 0, next_cursor: null };
  });
  const user = userEvent.setup();
  render(<ActivityPage api={api(undefined, undefined, loadOperations)} now={NOW} />);

  expect(screen.getByLabelText("Loading activity")).toHaveAttribute("aria-busy", "true");
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("operation projection unavailable");
  expect(
    screen.queryByRole("region", { name: "Activity history coverage" }),
  ).not.toBeInTheDocument();
  await user.click(within(alert).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.getByText("No activity yet")).toBeVisible());
  expect(loadOperations).toHaveBeenCalledTimes(2);
});

test("clears dynamic filters that are no longer available after refresh", async () => {
  const loadOperations = vi
    .fn()
    .mockResolvedValueOnce({
      operations: [
        jobActivity(
          "operation-1",
          "recipe-install",
          "running",
          "Recipe install running",
          "2026-08-15T11:58:00Z",
        ),
      ],
      next_cursor: null,
      total: 1,
    })
    .mockResolvedValueOnce({ operations: [], next_cursor: null, total: 0 });
  const user = userEvent.setup();
  render(<ActivityPage api={api(undefined, undefined, loadOperations)} now={NOW} />);
  await screen.findByRole("heading", { name: /Recipe install running$/ });

  await user.selectOptions(screen.getByLabelText("Operator"), "Vonk Forge");
  expect(screen.getByLabelText("Operator")).toHaveValue("Vonk Forge");
  await user.click(screen.getByRole("button", { name: "Refresh activity" }));

  await waitFor(() => expect(loadOperations).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(screen.getByLabelText("Operator")).toHaveValue(""));
  expect(screen.getByText("No activity yet")).toBeVisible();
});

test("resets pagination busy state when a new activity load supersedes load-more", async () => {
  const never = new Promise<never>(() => undefined);
  const firstOperations = vi
    .fn()
    .mockResolvedValueOnce({
      operations: [
        jobActivity(
          "operation-1",
          "recipe-install",
          "running",
          "Recipe install running",
          "2026-08-15T11:58:00Z",
        ),
      ],
      next_cursor: "older",
      total: 2,
    })
    .mockReturnValueOnce(never);
  const firstApi = api(undefined, undefined, firstOperations);
  const secondApi = api(undefined, undefined, noOperations());
  const user = userEvent.setup();
  const view = render(<ActivityPage api={firstApi} now={NOW} />);
  await screen.findByRole("heading", { name: /Recipe install running$/ });
  await user.click(screen.getByRole("button", { name: "Load older operations" }));
  expect(screen.getByRole("button", { name: "Loading older operations…" })).toBeDisabled();

  view.rerender(<ActivityPage api={secondApi} now={NOW} />);
  await waitFor(() => expect(screen.getByText("No activity yet")).toBeVisible());
  expect(screen.getByRole("button", { name: "Refresh activity" })).toBeEnabled();
});

test("shows a full retryable error when operations fail to load", async () => {
  const user = userEvent.setup();
  const client = api();
  vi.mocked(client.operations).mockRejectedValue(new Error("operations unavailable"));
  render(<ActivityPage api={client} now={NOW} />);

  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Unable to load activity");
  expect(
    screen.queryByRole("region", { name: "Activity history coverage" }),
  ).not.toBeInTheDocument();
  await user.click(within(alert).getByRole("button", { name: "Retry" }));
  expect(client.operations).toHaveBeenCalledTimes(2);
});

test("discloses bounded API windows and loads older operations when a cursor is available", async () => {
  const loadOperations = vi
    .fn()
    .mockResolvedValueOnce({
      operations: [
        jobActivity(
          "operation-new",
          "recipe-install",
          "running",
          "Recipe install running",
          "2026-08-15T11:58:00Z",
        ),
      ],
      next_cursor: "older-page",
      total: 2,
    })
    .mockResolvedValueOnce({
      operations: [
        jobActivity(
          "operation-old",
          "recipe-stop",
          "succeeded",
          "Recipe stop finished",
          "2026-08-14T11:58:00Z",
        ),
      ],
      next_cursor: null,
      total: 2,
    });
  const user = userEvent.setup();
  render(<ActivityPage api={api(undefined, undefined, loadOperations)} now={NOW} />);

  const coverage = await screen.findByRole("region", { name: "Activity history coverage" });
  expect(within(coverage).getByRole("status")).toHaveTextContent(
    "Showing 1 loaded event. Load older activity below.",
  );
  const counts = within(coverage).getByText(/Loaded 1 of 2 operations/);
  expect(counts).not.toBeVisible();
  await user.click(within(coverage).getByText("History coverage"));
  expect(counts).toBeVisible();
  expect(coverage).toHaveTextContent("Loaded 1 of 2 operations");
  await user.click(screen.getByRole("button", { name: "Load older operations" }));

  expect(await screen.findByRole("heading", { name: /Recipe stop finished$/ })).toBeVisible();
  expect(screen.getByRole("region", { name: "Activity history coverage" })).toHaveTextContent(
    "Loaded 2 of 2 operations",
  );
  expect(loadOperations).toHaveBeenNthCalledWith(2, "older-page", undefined, expect.anything());
  expect(screen.queryByRole("button", { name: "Load older operations" })).not.toBeInTheDocument();
});

function canonicalOperation(overrides: Partial<OperationDetail> = {}): OperationDetail {
  return {
    id: "profile-attempt-1",
    parent_id: null,
    kind: "profile.load",
    state: "failed",
    summary: "Profile load failed",
    attempt: 1,
    node_ids: [TARGET_ID],
    created_at: "2026-08-15T12:00:00Z",
    progress: { phase: "prepare", completed_bytes: 0, total_bytes_known: false },
    failure: {
      error_code: "child_operation_failed",
      summary: "Profile load failed",
      detail: "Image verification failed on Mia Lab Spark.",
      retryable: false,
      uncertain: true,
    },
    recovery: {
      uncertain: true,
      actions: ["inspect"],
      explanation: "Inspect the observed profile state.",
    },
    ...overrides,
  };
}

function canonicalApi(operations: OperationDetail[]) {
  return api(undefined, undefined, operationsOf(...operations));
}

test("shows reason-only and long canonical agent evidence without dropping it", async () => {
  const reason = "Worker could not acquire runtime image";
  const summary = "Image preparation failed. ".repeat(20);
  const operations = [
    canonicalOperation({ id: "reason-only", kind: "recipe.start.v1", failure: { reason } }),
    canonicalOperation({
      id: "long-failure",
      kind: "recipe.start.v1",
      failure: { error_code: "runtime_image.transport_failed", summary },
    }),
  ];
  render(<ActivityPage api={canonicalApi(operations)} now={NOW} />);
  expect(await screen.findByText(reason)).toBeVisible();
  expect(screen.getByText(summary.trim())).toBeVisible();
});

test("retains actionable cache failure guidance and retry timing in Activity", async () => {
  const failure = {
    code: "access_denied",
    detail: "Accept the model access terms on Hugging Face.",
    retryable: false,
    recovery_actions: ["open_model_access", "check_access_and_resume"] as const,
    retry_time: "2026-08-15T12:05:00Z",
    retry_after_seconds: 300,
  };
  const operation = canonicalOperation({
    kind: "model-cache.download",
    failure: { ...failure, recovery_actions: [...failure.recovery_actions] },
  });
  render(<ActivityPage api={canonicalApi([operation])} now={NOW} />);
  expect(await screen.findByText(failure.detail)).toBeVisible();
  expect(screen.getByRole("list", { name: "Recovery steps" })).toHaveTextContent(
    "Check access and resume",
  );
  expect(screen.getByText(failure.retry_time)).toBeVisible();
});

test("downloads diagnostics for the exact failed attempt without losing the error", async () => {
  const operation = canonicalOperation({
    attempt: 3,
    evidence_download: { href: "/api/operations/profile-attempt-1/evidence?attempt=3" },
  });
  render(<ActivityPage api={canonicalApi([operation])} now={NOW} />);
  expect(await screen.findByText("Profile load failed")).toBeVisible();
  expect(screen.getByRole("link", { name: "Download diagnostics" })).toHaveAttribute(
    "href",
    "/api/operations/profile-attempt-1/evidence?attempt=3",
  );
  expect(screen.getByText("Image verification failed on Mia Lab Spark.")).toBeVisible();
});

test("shows canonical profile failure, attempt and uncertain recovery directly in both views", async () => {
  const user = userEvent.setup();
  const client = canonicalApi([canonicalOperation()]);
  render(<ActivityPage api={client} now={NOW} />);
  expect(await screen.findByText("Profile load failed")).toBeVisible();
  expect(screen.getByText("Image verification failed on Mia Lab Spark.")).toBeVisible();
  expect(screen.getByText(/^Attempt 1/)).toBeVisible();
  expect(screen.getByText(/Outcome uncertain/)).toBeVisible();
  expect(client.job).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button", { name: "Table" }));
  expect(screen.getByText("Profile load failed")).toBeVisible();
  await user.type(screen.getByLabelText("Search activity"), "verification failed");
  expect(screen.getByText("Profile load failed")).toBeVisible();
});

test("canonical operations poll current detail while active", async () => {
  const first = canonicalOperation({
    state: "running",
    failure: null,
    recovery: { actions: ["inspect"], uncertain: false },
  });
  const client = canonicalApi([first]);
  vi.mocked(client.operation).mockResolvedValue({
    ...first,
    state: "succeeded",
    summary: "Profile load finished",
    progress: { phase: "final_verify", completed_bytes: 0, total_bytes_known: false },
  });
  vi.useFakeTimers();
  render(<ActivityPage api={client} now={NOW} />);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5_001);
  });
  vi.useRealTimers();
  expect(client.operation).toHaveBeenCalledWith(first.id);
  expect(await screen.findByRole("heading", { name: /Profile load finished$/ })).toBeVisible();
});

test("paginates operations after a partial page error", async () => {
  const user = userEvent.setup();
  const first = canonicalOperation();
  const second = canonicalOperation({ id: "older-operation", kind: "profile.load" });
  const client = canonicalApi([first]);
  vi.mocked(client.operations)
    .mockResolvedValueOnce({ operations: [first], next_cursor: "operations-next", total: 2 })
    .mockRejectedValueOnce(new Error("cursor fetch failed"))
    .mockResolvedValueOnce({ operations: [first, second], next_cursor: null, total: 2 });
  render(<ActivityPage api={client} now={NOW} />);
  await user.click(await screen.findByRole("button", { name: "Load older operations" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Older operations could not be loaded",
  );
  await user.click(screen.getByRole("button", { name: "Load older operations" }));
  expect(
    (await screen.findAllByRole("heading", { name: /Profile load failed$/ }))[0],
  ).toBeVisible();
  expect(client.operations).toHaveBeenNthCalledWith(
    3,
    "operations-next",
    undefined,
    expect.anything(),
  );
  expect(screen.getAllByText("Profile load failed")).toHaveLength(2);
  expect(screen.getByRole("region", { name: "Activity history coverage" })).toHaveTextContent(
    "Loaded 2 of 2 operations",
  );
});

test("server-side filters are sent to the operations API and kept in the URL", async () => {
  const user = userEvent.setup();
  const client = api();
  render(<ActivityPage api={client} now={NOW} />);
  await screen.findByRole("heading", { name: /Recipe start finished$/ });
  const stateSelect = screen.getByLabelText("Operation state");
  const stateOptions = Array.from(stateSelect.querySelectorAll("option"))
    .map((option) => option.value)
    .filter(Boolean);
  expect(stateOptions).toEqual([...LIFECYCLE_STATES]);
  await user.selectOptions(stateSelect, "failed");
  await user.selectOptions(screen.getByLabelText("Spark"), TARGET_ID);
  await waitFor(() =>
    expect(client.operations).toHaveBeenLastCalledWith(undefined, expect.anything(), {
      state: "failed",
      target: TARGET_ID,
      requestId: undefined,
    }),
  );
  expect(location.search).toContain("state=failed");
  await user.click(screen.getByRole("button", { name: "Clear filters" }));
  await waitFor(() => expect(location.search).toBe(""));
});

it("shows unknown job observations without invented progress counts and refreshes", async () => {
  const user = userEvent.setup();
  const loadJob = vi
    .fn()
    .mockResolvedValueOnce({
      id: "operation-1",
      kind: "recipe-install",
      state: "needs-operator",
      authority_revision: "a".repeat(64),
      targets: [TARGET_ID],
      target_total: 1,
      current_attempt: 1,
      operations: null,
      operation_total: null,
      progress: null,
      projection_issue:
        "Operation observations are unavailable; progress and step membership are unknown.",
    })
    .mockResolvedValue({
      id: "operation-1",
      kind: "recipe-install",
      state: "running",
      authority_revision: "a".repeat(64),
      targets: [TARGET_ID],
      target_total: 1,
      current_attempt: 1,
      operations: [],
      operation_total: 1,
      progress: { completed: 0, failed: 0, running: 1, total: 1 },
      projection_issue: null,
    });
  render(<ActivityPage api={api(loadJob)} now={NOW} />);
  await user.click(await screen.findByText("View operation progress"));
  expect(await screen.findByText(/progress and step membership are unknown/)).toBeVisible();
  expect(screen.queryByRole("region", { name: "Operation progress" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Refresh details" }));
  expect(await screen.findByRole("region", { name: "Operation progress" })).toHaveTextContent(
    "Running1",
  );
});

it("preserves visible activity when current operation membership is unknown", async () => {
  const user = userEvent.setup();
  const loadOperations = vi
    .fn()
    .mockResolvedValueOnce({ operations: recordedOperations(), total: 3, next_cursor: null })
    .mockResolvedValueOnce({
      operations: null,
      total: null,
      projection_issue: "Stored observations are unreadable; membership is unknown.",
    })
    .mockResolvedValue({ operations: recordedOperations(), total: 3, next_cursor: null });
  render(<ActivityPage api={api(undefined, undefined, loadOperations)} now={NOW} />);
  await screen.findByRole("region", { name: "Activity history coverage" });
  await user.click(screen.getByRole("button", { name: "Refresh activity" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("membership is unknown");
  expect(screen.getByRole("region", { name: "Activity history coverage" })).toHaveTextContent(
    "Operations are unavailable",
  );
  await user.click(screen.getByRole("button", { name: "Refresh activity" }));
  await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
  expect(screen.getByRole("region", { name: "Activity history coverage" })).toHaveTextContent(
    "Loaded 3 of 3 operations",
  );
});

test("keeps known operation state visible when one fact exceeds its response budget, then refreshes", async () => {
  const user = userEvent.setup();
  const initial = canonicalOperation({
    state: "needs_operator",
    failure: null,
    progress: null,
    recovery: { actions: ["inspect"], uncertain: false },
    projection_issues: [
      {
        field: "progress",
        reason: "response-budget-exceeded",
        observed_bytes: 1500000,
        budget_bytes: 1048576,
      },
    ],
  });
  const client = canonicalApi([initial]);
  vi.mocked(client.operation).mockResolvedValue({
    ...initial,
    projection_issues: null,
    progress: { phase: "copying", completed_bytes: 12, total_bytes: 24, total_bytes_known: true },
  });
  render(<ActivityPage api={client} now={NOW} />);
  expect(await screen.findByText(/Progress unavailable: this observation requires/)).toBeVisible();
  expect(screen.getByText(/Operation identity and state remain known/)).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Refresh operation" }));
  await waitFor(() =>
    expect(
      screen.queryByText(/Progress unavailable: this observation requires/),
    ).not.toBeInTheDocument(),
  );
  expect(client.operation).toHaveBeenCalledWith(initial.id);
});

test("reloads the first page when Load more is refused for an invalid cursor", async () => {
  const loadOperations = vi
    .fn()
    .mockResolvedValueOnce({
      operations: [
        jobActivity(
          "operation-1",
          "recipe-install",
          "running",
          "Recipe install running",
          "2026-08-15T11:58:00Z",
        ),
      ],
      next_cursor: "stale",
      total: 2,
    })
    .mockRejectedValueOnce(new ApiError(422, "operation cursor is invalid"))
    .mockResolvedValueOnce({
      operations: [
        jobActivity(
          "operation-1",
          "recipe-install",
          "running",
          "Recipe install running",
          "2026-08-15T11:58:00Z",
        ),
      ],
      next_cursor: "fresh",
      total: 2,
    });
  const user = userEvent.setup();
  render(<ActivityPage api={api(undefined, undefined, loadOperations)} now={NOW} />);
  await screen.findByRole("heading", { name: /Recipe install running$/ });
  await user.click(screen.getByRole("button", { name: "Load older operations" }));

  await waitFor(() => expect(loadOperations).toHaveBeenCalledTimes(3));
  expect(loadOperations.mock.calls[2]?.[0]).toBeUndefined();
  expect(await screen.findByRole("button", { name: "Load older operations" })).toBeEnabled();
});

test("leads with the workload the Controller names, else with the Sparks", async () => {
  render(
    <ActivityPage
      api={canonicalApi([
        canonicalOperation({ id: "op-w", subject: "h3video", summary: "Job running" }),
        canonicalOperation({ id: "op-s", summary: "Recipe start finished" }),
      ])}
      now={NOW}
    />,
  );
  expect(await screen.findByRole("heading", { name: "h3video · Job running" })).toBeVisible();
  expect(
    screen.getByRole("heading", { name: /Mia Lab Spark.* · Recipe start finished/ }),
  ).toBeVisible();
});

test("an operation that updates itself offers no Refresh operation", async () => {
  // Break caught: a manual button on a card that already polls every five seconds.
  const running = canonicalOperation({
    id: "live",
    kind: "recipe.start",
    state: "running",
    failure: null,
  });
  render(<ActivityPage api={canonicalApi([running])} now={NOW} />);
  expect(await screen.findByText(/Updates automatically/)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Refresh operation" })).toBeNull();
});

test("Refresh operation is not offered for a finished operation", async () => {
  // Break caught: a completed operation keeps a button that can only re-read the same answer.
  const finished = canonicalOperation({
    id: "done",
    kind: "recipe.start",
    state: "succeeded",
    failure: null,
  });
  render(<ActivityPage api={canonicalApi([finished])} now={NOW} />);
  await screen.findByText(/Attempt 1/);
  expect(screen.queryByRole("button", { name: "Refresh operation" })).toBeNull();
});

test("an operation waiting for an operator keeps Refresh operation", async () => {
  // Break caught: Refresh is hidden on live work whose state is not "in progress".
  const waiting = canonicalOperation({
    id: "waiting",
    kind: "recipe.start",
    state: "needs_operator",
    failure: null,
  });
  render(<ActivityPage api={canonicalApi([waiting])} now={NOW} />);
  expect(await screen.findByRole("button", { name: "Refresh operation" })).toBeVisible();
});

test("the filters are one row with More filters, and ?status= opens the page filtered", async () => {
  // Break caught: seven stacked filters push the events below the fold, and a linked count opens unfiltered.
  history.replaceState(null, "", "/activity?status=unsuccessful");
  const user = userEvent.setup();
  render(<ActivityPage api={canonicalApi(recordedOperations())} now={NOW} />);
  expect(await screen.findByRole("combobox", { name: "Status" })).toHaveValue("unsuccessful");
  // The link's status is the page's own filter from here on, not a URL it must keep in step.
  expect(location.search).toBe("");
  expect(
    screen.getByRole("group", { name: "Activity view" }).closest(".page-header-actions"),
  ).not.toBeNull();
  expect(screen.getAllByRole("heading", { level: 2 })).toHaveLength(1);
  const more = screen.getByRole("button", { name: "More filters" });
  expect(more).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("combobox", { name: "Operator" })).toBeNull();
  await user.click(more);
  expect(screen.getByRole("combobox", { name: "Operator" })).toBeVisible();
  await user.selectOptions(screen.getByRole("combobox", { name: "Sort" }), "attention");
  expect(screen.getByRole("button", { name: "More filters (1)" })).toBeVisible();
  history.replaceState(null, "", "/");
});

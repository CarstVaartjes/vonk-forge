import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "../app";
import {
  libraryViewSnapshot,
  minimalLibraryDetail,
  modelLibrary,
  recipeLibrary,
} from "../test-fixtures/library";
import { CacheOperationKind } from "../api/vocabulary.generated";
import type { ControlApi, VisualFleetSnapshot } from "../api/types";
import { hasLivePreparation, loadLibraryView, withObservedFleet } from "./library";
import { afterEach, vi } from "vitest";
import { ApiClient } from "../api/client";

afterEach(() => vi.unstubAllGlobals());

test("loads recipes for uncached models through the real API client", async () => {
  // The server narrows to what is cached only when asked with `cached`.
  // Stubbing ControlApi.recipeLibrary directly would conceal a stray flag.
  vi.stubGlobal("fetch", async (request: Request) => {
    const url = new URL(request.url);
    const body =
      url.pathname === "/api/model/library"
        ? {
            ...modelLibrary,
            models: modelLibrary.models.map((model) => ({
              ...model,
              local: { ...model.local, controller: "not_cached" },
            })),
          }
        : url.searchParams.has("cached")
          ? { ...recipeLibrary, recipes: [] }
          : recipeLibrary;
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  });
  const snapshot = await loadLibraryView(new ApiClient(), new AbortController().signal);
  expect(snapshot.models.some((model) => model.recipes.length > 0)).toBe(true);
});

test("does not attach a recipe to another revision of the same model selector", async () => {
  const original = modelLibrary.models.find((model) =>
    recipeLibrary.recipes.some((recipe) => recipe.model_selectors.includes(model.selector)),
  )!;
  const changed = {
    ...original,
    identity: { ...original.identity, content_sha256: "f".repeat(64) },
  };
  const api = {
    modelLibrary: async () => ({ ...modelLibrary, models: [original, changed] }),
    recipeLibrary: async () => recipeLibrary,
  } as unknown as ControlApi;
  const snapshot = await loadLibraryView(api, new AbortController().signal);
  expect(snapshot.models[0]!.recipes.length).toBeGreaterThan(0);
  expect(snapshot.models[1]!.recipes).toHaveLength(0);
});

const libraryApi = {
  modelLibrary: async () => modelLibrary,
  recipeLibrary: async () => recipeLibrary,
};

test("renders the canonical model and recipe workcell", async () => {
  history.replaceState(null, "", "/library");
  render(<App api={libraryApi as unknown as ControlApi} />);
  expect(await screen.findByRole("heading", { name: "Library" })).toBeVisible();
  expect(screen.getByLabelText("Models")).toBeVisible();
  expect(screen.getByLabelText("Recipes matching selected Model")).toBeVisible();
  expect(
    screen.queryByRole("button", { name: /sync|import|prepare catalog/i }),
  ).not.toBeInTheDocument();
  expect(screen.queryByText(/sync|import|prepare catalog/i)).not.toBeInTheDocument();
});
test("keeps the exact model filter addressable", async () => {
  history.replaceState(null, "", "/library?view=models");
  render(<App api={libraryApi as unknown as ControlApi} />);
  expect(await screen.findByRole("heading", { name: "Models" })).toBeVisible();
  fireEvent.click(screen.getByText("Filters"));
  expect(screen.getByRole("combobox", { name: "Filter exact model" })).toBeVisible();
});
test("merges paged Library responses beyond the first 100 Models", async () => {
  const extraModels = Array.from({ length: 9 }, (_, index) => ({
    ...modelLibrary.models[0]!,
    selector: `paged-model-${index}`,
    identity: {
      ...modelLibrary.models[0]!.identity,
      slug: `paged-model-${index}`,
      content_sha256: `${index}`.repeat(64).slice(0, 64),
    },
  }));
  const calls: Array<string | undefined> = [];
  const api = {
    modelLibrary: async (cursor?: string) => {
      calls.push(cursor);
      return cursor
        ? { ...modelLibrary, models: extraModels, next_cursor: null }
        : { ...modelLibrary, next_cursor: "page-2" };
    },
    recipeLibrary: async () => recipeLibrary,
  } as unknown as ControlApi;
  const merged = await loadLibraryView(api, new AbortController().signal);
  expect(merged.models).toHaveLength(101);
  expect(calls).toEqual([undefined, "page-2"]);
});

type LibraryRequest = {
  cursor?: string | undefined;
  sort?: string | undefined;
  updatedSince?: string | undefined;
};

function pagedLibraryApi(calls: LibraryRequest[], api: Partial<ControlApi> = {}) {
  return {
    modelLibrary: async (cursor?: string, sort?: string, updatedSince?: string) => {
      calls.push({ cursor, sort, updatedSince });
      return { ...modelLibrary, next_cursor: cursor ? null : "page-2" };
    },
    recipeLibrary: async () => recipeLibrary,
    ...api,
  } as unknown as ControlApi;
}

test("restarts from the first page when the server sort changes", async () => {
  // Break caught: changing the sort only rewrites the URL, while the Library
  // keeps the cursor from the previous ordering (or never re-requests), so the
  // visible order is one page of the old order instead of the server's whole
  // library order.
  history.replaceState(null, "", "/library");
  const calls: LibraryRequest[] = [];
  render(<App api={pagedLibraryApi(calls)} />);
  await waitFor(() => expect(calls.map((call) => call.cursor)).toEqual([undefined, "page-2"]));

  fireEvent.change(screen.getByRole("combobox", { name: "Sort Library" }), {
    target: { value: "name" },
  });
  await waitFor(() => expect(calls.some((call) => call.sort === "name")).toBe(true));
  const reload = calls.find((call) => call.sort === "name")!;
  expect(reload.cursor).toBeUndefined();
  expect(reload.updatedSince).toBeUndefined();
});

test("restarts from the first page with the recency window as updated_since", async () => {
  // Break caught: the recency control changes the visible URL but the request
  // carries no updated_since (or reuses the old cursor), so the library shows
  // stale entries the operator asked to exclude.
  history.replaceState(null, "", "/library");
  const calls: LibraryRequest[] = [];
  render(<App api={pagedLibraryApi(calls)} />);
  await waitFor(() => expect(calls.map((call) => call.cursor)).toEqual([undefined, "page-2"]));

  fireEvent.change(screen.getByRole("combobox", { name: "Filter updated" }), {
    target: { value: "7d" },
  });
  await waitFor(() => expect(calls.some((call) => call.updatedSince !== undefined)).toBe(true));
  const reload = calls.find((call) => call.updatedSince !== undefined)!;
  expect(reload.cursor).toBeUndefined();
  const age = Date.now() - Date.parse(reload.updatedSince!);
  expect(age).toBeGreaterThan(6 * 24 * 3_600_000);
  expect(age).toBeLessThan(8 * 24 * 3_600_000);
});

test("reproduces a shared sort and recency link on the first request", async () => {
  // Break caught: the page stores the controls in the URL but seeds the request
  // only from component state, so opening a shared link drops the ordering and
  // shows the server default instead.
  history.replaceState(null, "", "/library?sort=name&updated=31d");
  const calls: LibraryRequest[] = [];
  render(<App api={pagedLibraryApi(calls)} />);
  await waitFor(() => expect(calls.length).toBeGreaterThan(0));
  expect(calls[0]!.cursor).toBeUndefined();
  expect(calls[0]!.sort).toBe("name");
  const age = Date.now() - Date.parse(calls[0]!.updatedSince!);
  expect(age).toBeGreaterThan(30 * 24 * 3_600_000);
  expect(age).toBeLessThan(32 * 24 * 3_600_000);
});

test("offers artifact jobs the running runs of this exact recipe revision from the fleet", () => {
  const revision = minimalLibraryDetail.recipe.recipe_revision_id;
  const presence = (run_id: string, recipe_revision_id: string, run_state: string) => ({
    run_id,
    recipe_revision_id,
    run_state,
  });
  const fleet = {
    nodes: [
      {
        installed: [],
        loaded: [
          presence("run-a", revision, "running"),
          presence("run-old", "other-revision", "running"),
        ],
      },
      {
        installed: [],
        loaded: [presence("run-a", revision, "running"), presence("run-b", revision, "stopping")],
      },
    ],
  } as unknown as VisualFleetSnapshot;
  expect(withObservedFleet(minimalLibraryDetail, fleet)!.operational_state.runs).toEqual([
    { run_id: "run-a", state: "running" },
  ]);
});

test("counts the installations of this exact recipe revision from the fleet", () => {
  const revision = minimalLibraryDetail.recipe.recipe_revision_id;
  const installed = (installation_id: string, recipe_revision_id: string) => ({
    installation_id,
    recipe_revision_id,
  });
  const fleet = {
    nodes: [
      { installed: [installed("i-1", revision), installed("i-old", "other")], loaded: [] },
      { installed: [installed("i-1", revision), installed("i-2", revision)], loaded: [] },
    ],
  } as unknown as VisualFleetSnapshot;
  expect(withObservedFleet(minimalLibraryDetail, fleet)!.operational_state.installations).toEqual([
    "i-1",
    "i-2",
  ]);
});

test("a live preparation keeps the library reading, without a cutoff", () => {
  const idle = libraryViewSnapshot;
  expect(hasLivePreparation(idle)).toBe(false);
  const model = idle.models[0]!;
  const preparing = {
    ...idle,
    models: [{ ...model, actions: [CacheOperationKind.CANCEL, CacheOperationKind.FOLLOW] }],
  };
  expect(hasLivePreparation(preparing)).toBe(true);
});

test("assesses placement only when the library fleet filter is requested", async () => {
  const seen: URL[] = [];
  vi.stubGlobal("fetch", async (request: Request) => {
    const url = new URL(request.url);
    seen.push(url);
    return new Response(
      JSON.stringify(url.pathname === "/api/model/library" ? modelLibrary : recipeLibrary),
      { status: 200, headers: { "Content-Type": "application/json" } },
    );
  });
  await loadLibraryView(new ApiClient(), new AbortController().signal);
  expect(
    seen.find((url) => url.pathname === "/api/recipe/library")!.searchParams.has("fits_fleet"),
  ).toBe(false);
  seen.length = 0;
  await loadLibraryView(new ApiClient(), new AbortController().signal, undefined, undefined, true);
  expect(
    seen.find((url) => url.pathname === "/api/recipe/library")!.searchParams.get("fits_fleet"),
  ).toBe("true");
});

test("projects measured disk bytes without carrying per-file or cache dedup fields", async () => {
  // Catches billing the document size after the Controller measured shared objects,
  // or keeping the Models-not-files view model tied to file-dedup accounting.
  const usage = {
    disk_bytes: 12,
    unique_bytes: 3,
    shared_bytes: 9,
    retained_revisions: [
      { content_sha256: "a".repeat(64), unique_bytes: 2, owners: ["installation owner-1"] },
    ],
  };
  const api = {
    modelLibrary: async () => ({
      ...modelLibrary,
      models: [{ ...modelLibrary.models[0]!, resources: { disk_bytes: 12 }, cache_usage: usage }],
    }),
    recipeLibrary: async () => ({ ...recipeLibrary, recipes: [] }),
  } as unknown as ControlApi;
  const snapshot = await loadLibraryView(api, new AbortController().signal);
  expect(snapshot.models[0]!.model_bytes).toBe(12);
  expect(snapshot.models[0]).not.toHaveProperty("cache_usage");
  expect(snapshot.models[0]).not.toHaveProperty("model_file_count");
});

test("keeps storage observation age, failure and cadence visible on an empty model page", async () => {
  // Catches dropping response-level metadata while projecting an empty result.
  const { ModelStorageObservationReason } = await import("../api/vocabulary.generated");
  const { LibraryStorageObservation } = await import("./library");
  const observed = new Date(Date.now() - 120_000).toISOString();
  const api = {
    modelLibrary: async () => ({
      ...modelLibrary,
      models: [],
      storage_observed_at: observed,
      storage_reason: ModelStorageObservationReason.FAILED,
      storage_error_type: "OSError",
      storage_refresh_seconds: 73,
    }),
    recipeLibrary: async () => recipeLibrary,
  } as unknown as ControlApi;
  const snapshot = await loadLibraryView(api, new AbortController().signal);
  render(<LibraryStorageObservation snapshot={snapshot} />);
  expect(screen.getByText(/Storage bytes: observed/)).toBeVisible();
  expect(
    screen.getByText(new RegExp(`${ModelStorageObservationReason.FAILED}: OSError`)),
  ).toBeVisible();
  expect(screen.getByText(/checked every 73s/)).toBeVisible();
  expect(screen.getByText("2 minutes ago")).toHaveAttribute("dateTime", observed);
});

test("typing in the Library search keeps focus in the input", async () => {
  history.replaceState(null, "", "/library");
  render(<App api={libraryApi as unknown as ControlApi} />);
  const input = await screen.findByLabelText("Search Library");
  input.focus();
  for (const text of ["q", "qw", "qwe"]) {
    fireEvent.change(input, { target: { value: text } });
    await waitFor(() => expect(location.search).toContain(`q=${text}`));
    await Promise.resolve();
    expect(input).toHaveFocus();
  }
});

test("exiting the Spark workspace moves focus to the heading", async () => {
  history.replaceState(null, "", "/library?spark=node-1");
  render(<App api={libraryApi as unknown as ControlApi} />);
  const exit = await screen.findByRole("link", { name: "Exit Spark workspace" });
  exit.focus();
  fireEvent.click(exit);
  await waitFor(() => expect(location.search).toBe(""));
  await waitFor(() => expect(screen.getByRole("heading", { name: "Library" })).toHaveFocus());
});

test("a modified click on an in-app link is left to the browser; a plain click navigates", async () => {
  history.replaceState(null, "", "/library");
  render(<App api={libraryApi as unknown as ControlApi} />);
  const link = await screen.findByRole("link", { name: "Models" });
  // fireEvent returns false when the default was prevented.
  expect(fireEvent.click(link, { ctrlKey: true })).toBe(true);
  expect(location.search).toBe("");
  expect(fireEvent.click(link)).toBe(false);
  await waitFor(() => expect(location.search).toContain("view=models"));
});

test("one quiet sync line; commit, counters and storage cadence sit in its details", async () => {
  history.replaceState(null, "", "/library");
  const status = {
    state: "current",
    created_at: "2026-01-01T00:00:00Z",
    completed_at: "2026-01-01T00:01:00Z",
    commit: "abcdef123456".repeat(3),
    expected_commit: null,
    imported_count: 1,
    updated_count: 0,
    unchanged_count: 2,
    skipped_count: 0,
    withdrawn_count: 0,
    total_count: 3,
    problems: [],
    stale_recipes: [],
    last_error: null,
  };
  const library = { version: "5.2.0", updated_at: "2026-01-01T00:00:00Z" };
  const api = {
    ...libraryApi,
    modelLibrary: async () => ({ ...modelLibrary, library }),
    recipeLibrary: async () => ({ ...recipeLibrary, library }),
    catalogSyncStatus: async () => status,
  } as unknown as ControlApi;
  render(<App api={api} />);
  const line = await screen.findByText(/Recipe library v/);
  expect(line).toHaveTextContent(/synced/);
  expect(screen.getAllByText(/Recipe library v/)).toHaveLength(1);
  expect(screen.getByText("abcdef123456")).not.toBeVisible();
  expect(screen.queryByText(/imported/)).not.toBeVisible();
  fireEvent.click(screen.getByText("Details"));
  expect(screen.getByText("abcdef123456")).toBeVisible();
});

test("degraded storage observation opens the sync details by itself", async () => {
  history.replaceState(null, "", "/library");
  const { ModelStorageObservationReason } = await import("../api/vocabulary.generated");
  const api = {
    ...libraryApi,
    modelLibrary: async () => ({
      ...modelLibrary,
      storage_reason: ModelStorageObservationReason.FAILED,
      storage_error_type: "OSError",
    }),
  } as unknown as ControlApi;
  render(<App api={api} />);
  expect(await screen.findByText(/FAILED|failed/i, { selector: "p" })).toBeVisible();
});

test("Fits fleet can be turned on from a fresh load and asks for fits_fleet", async () => {
  history.replaceState(null, "", "/library");
  const fits: Array<boolean | undefined> = [];
  const api = {
    ...libraryApi,
    recipeLibrary: async (
      _cursor?: string,
      _sort?: string,
      _updated?: string,
      _signal?: AbortSignal,
      fitsFleet?: boolean,
    ) => {
      fits.push(fitsFleet);
      return recipeLibrary;
    },
  } as unknown as ControlApi;
  render(<App api={api} />);
  const toggle = await screen.findByRole("checkbox", { name: "Fits fleet" });
  expect(toggle).toBeEnabled();
  fireEvent.click(toggle);
  await waitFor(() => expect(fits).toContain(true));
});

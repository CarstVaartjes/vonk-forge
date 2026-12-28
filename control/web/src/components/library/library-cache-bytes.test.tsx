import { render, screen } from "@testing-library/react";
import type { ControlApi, LibraryViewModel } from "../../api/types";
import { libraryViewSnapshot } from "../../test-fixtures/library";
import { LibraryModelsView } from "./library-models-view";
import { EMPTY_LIBRARY_WORKCELL_FILTERS, LibraryWorkcell } from "./library-workcell";
import { LibraryPath, modelKey } from "../../lib/routes";

function legacyModel(): LibraryViewModel {
  return {
    ...libraryViewSnapshot.models[0]!,
    model_bytes: 12,
    model_file_count: 7,
    cache_usage: {
      disk_bytes: 12,
      unique_bytes: 3,
      shared_bytes: 9,
      retained_revisions: [
        { content_sha256: "a".repeat(64), unique_bytes: 2, owners: ["installation owner-1"] },
      ],
    },
  } as unknown as LibraryViewModel;
}

test("the Models detail keeps Size and drops per-file counts and cache dedup bytes", () => {
  // Catches bringing the Files/Unique/Shared rows back into the Models-not-files detail.
  render(
    <LibraryModelsView
      api={{} as ControlApi}
      entries={[]}
      modelInventory={[legacyModel()]}
      filters={EMPTY_LIBRARY_WORKCELL_FILTERS}
      onFiltersChange={() => undefined}
      onNavigate={() => undefined}
      onQueryChange={() => undefined}
      onRefresh={async () => undefined}
      path="/library?view=models"
      query=""
    />,
  );
  expect(screen.getByText("Size")).toBeVisible();
  expect(screen.getByText("12 B")).toBeVisible();
  expect(screen.queryByText("Files")).toBeNull();
  expect(screen.queryByText("Unique")).toBeNull();
  expect(screen.queryByText("Shared")).toBeNull();
  expect(screen.queryByText(/Previous revision retained/)).toBeNull();
  expect(screen.queryByText(/2 B unique/)).toBeNull();
});

test("the paired Model context keeps Size and drops file counts and cache dedup bytes", () => {
  const model = legacyModel();
  const snapshot = {
    ...libraryViewSnapshot,
    models: [model],
    unlinked_recipes: [],
  };
  render(
    <LibraryWorkcell
      api={{} as never}
      filters={EMPTY_LIBRARY_WORKCELL_FILTERS}
      onFiltersChange={() => undefined}
      onNavigate={() => undefined}
      onQueryChange={() => undefined}
      query=""
      route={{ kind: LibraryPath.MODELS, modelKey: modelKey(model.model) }}
      snapshot={snapshot}
    />,
  );
  expect(screen.getByText(/12 B ·/)).toBeVisible();
  expect(screen.queryByText(/\d+ files/)).toBeNull();
  expect(screen.queryByText(/unique/)).toBeNull();
  expect(screen.queryByText(/shared/)).toBeNull();
  expect(screen.queryByText(/Previous revision retained/)).toBeNull();
});

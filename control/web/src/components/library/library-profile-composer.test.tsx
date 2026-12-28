import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi } from "vitest";
import type { ControlApi, FleetProfile, LibraryViewRecipeDetail } from "../../api/types";
import { LibraryNodeNamesProvider } from "./library-node-names";
import { LibraryProfileComposer } from "./library-profile-composer";

const nodeId = "spk_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const detail = {
  recipe: { publisher: "vonk-forge", slug: "qwen-code", title: "Qwen Code" },
  model_documents: [{ model_document: { identity: { variant: "nvfp4" } } }],
  definition: { topology: { name: "single" } },
  placement: [
    {
      recommendations: [
        {
          eligible: true,
          node_ids: [nodeId],
          nodes: [{ node_id: nodeId, rank: 0, role: "leader", endpoint_owner: true }],
          topology_name: "single",
          load_state: "ready",
          install_state: "ready",
        },
      ],
    },
  ],
} as unknown as LibraryViewRecipeDetail;
const saved = { number: 1, name: "Qwen Code ready" } as unknown as FleetProfile;

test("autosaves a recipe choice using the shared numbered Profile API", async () => {
  const user = userEvent.setup();
  const autosaveProfile = vi.fn(async () => saved);
  const api = {
    profiles: vi.fn(async () => ({ profiles: [] })),
    autosaveProfile,
  } as unknown as ControlApi;
  render(
    <LibraryNodeNamesProvider names={{ [nodeId]: "Spark Alpha" }}>
      <LibraryProfileComposer api={api} detail={detail} />
    </LibraryNodeNamesProvider>,
  );

  await user.click(screen.getByRole("button", { name: "Add to Fleet Profile" }));
  await screen.findByRole("heading", { name: "Add recipe to a Fleet Profile" });
  await user.click(screen.getByRole("button", { name: "Create Fleet Profile" }));

  expect(autosaveProfile).toHaveBeenCalledWith(
    1,
    expect.objectContaining({
      assignments: [
        expect.objectContaining({
          recipe_selector: "vonk-forge/qwen-code",
          model_variant: "nvfp4",
          spark_ids: [nodeId],
        }),
      ],
    }),
  );
  expect(await screen.findByText("Qwen Code ready is ready")).toBeVisible();
});

test("shows the warnings a save answers with", async () => {
  const user = userEvent.setup();
  const warning = "model vonk-forge/qwen: revision 7 is unreadable";
  const api = {
    profiles: vi.fn(async () => ({ profiles: [] })),
    autosaveProfile: vi.fn(async () => ({ ...saved, warnings: [warning] })),
  } as unknown as ControlApi;
  render(
    <LibraryNodeNamesProvider names={{ [nodeId]: "Spark Alpha" }}>
      <LibraryProfileComposer api={api} detail={detail} />
    </LibraryNodeNamesProvider>,
  );

  await user.click(screen.getByRole("button", { name: "Add to Fleet Profile" }));
  await user.click(await screen.findByRole("button", { name: "Create Fleet Profile" }));

  expect(await screen.findByText(warning)).toBeVisible();
});

test("adding a recipe preserves the saved definition of existing assignments", async () => {
  const user = userEvent.setup();
  const definition = {
    name: "Stored",
    description: "Keep this",
    favorite: false,
    installation_policy: "exact",
    labels: { use: "draft" },
    assignments: [
      {
        recipe_selector: "vonk-forge/other-recipe",
        spark_ids: [nodeId],
        assignment_name: "installed-draft",
        model_variant: "precise-variant",
        desired_state: "installed",
      },
    ],
  };
  const existing = {
    number: 2,
    revision: 7,
    name: "Stored",
    status: "ready",
    definition,
    assignments: [
      {
        recipe_selector: "vonk-forge/other-recipe",
        spark_ids: [nodeId],
        observed_state: "Not loaded",
      },
    ],
  } as unknown as FleetProfile;
  const autosaveProfile = vi.fn(async () => existing);
  const api = {
    profiles: vi.fn(async () => ({ profiles: [existing] })),
    autosaveProfile,
  } as unknown as ControlApi;
  render(
    <LibraryNodeNamesProvider names={{ [nodeId]: "Spark Alpha" }}>
      <LibraryProfileComposer api={api} detail={detail} />
    </LibraryNodeNamesProvider>,
  );
  await user.click(screen.getByRole("button", { name: "Add to Fleet Profile" }));
  await screen.findByRole("option", { name: "Profile 2 · Stored · 1 workloads" });
  await waitFor(() => expect(screen.getByLabelText("Destination")).toBeEnabled());
  await user.selectOptions(screen.getByLabelText("Destination"), "2");
  await user.click(screen.getByRole("button", { name: "Add workload" }));
  expect(autosaveProfile).toHaveBeenCalledWith(2, {
    ...definition,
    expected_revision: 7,
    assignments: [
      definition.assignments[0],
      expect.objectContaining({
        recipe_selector: "vonk-forge/qwen-code",
        desired_state: "running",
      }),
    ],
  });
});

const options = [
  {
    name: "verification",
    label: "Verification",
    help: "How drafted tokens are verified.",
    choices: [
      { value: "standard", label: "Standard", help: "All.", default: true, args: [], env: {} },
      {
        value: "adaptive-k",
        label: "Adaptive",
        help: "Prefix.",
        default: false,
        args: [],
        env: {},
      },
    ],
  },
  {
    name: "projections",
    label: "Projections",
    help: "Dense weights.",
    choices: [
      { value: "stock", label: "Stock", help: "BF16.", default: true, args: [], env: {} },
      { value: "dense-fp8", label: "FP8", help: "FP8.", default: false, args: [], env: {} },
    ],
  },
];
const optioned = {
  ...detail,
  definition: { topology: { name: "single" }, options },
} as unknown as LibraryViewRecipeDetail;

test("untouched recipe options are saved explicitly with the recipe defaults", async () => {
  const user = userEvent.setup();
  const autosaveProfile = vi.fn(async () => saved);
  const api = {
    profiles: vi.fn(async () => ({ profiles: [] })),
    autosaveProfile,
  } as unknown as ControlApi;
  render(
    <LibraryNodeNamesProvider names={{ [nodeId]: "Spark Alpha" }}>
      <LibraryProfileComposer api={api} detail={optioned} />
    </LibraryNodeNamesProvider>,
  );
  await user.click(screen.getByRole("button", { name: "Add to Fleet Profile" }));
  expect(await screen.findByLabelText("Verification")).toHaveValue("standard");
  await user.click(screen.getByRole("button", { name: "Create Fleet Profile" }));
  expect(autosaveProfile).toHaveBeenCalledWith(
    1,
    expect.objectContaining({
      assignments: [
        expect.objectContaining({
          option_choices: { verification: "standard", projections: "stock" },
        }),
      ],
    }),
  );
});

test("a chosen recipe option is saved with the assignment", async () => {
  const user = userEvent.setup();
  const autosaveProfile = vi.fn(async () => saved);
  const api = {
    profiles: vi.fn(async () => ({ profiles: [] })),
    autosaveProfile,
  } as unknown as ControlApi;
  render(
    <LibraryNodeNamesProvider names={{ [nodeId]: "Spark Alpha" }}>
      <LibraryProfileComposer api={api} detail={optioned} />
    </LibraryNodeNamesProvider>,
  );
  await user.click(screen.getByRole("button", { name: "Add to Fleet Profile" }));
  await user.selectOptions(await screen.findByLabelText("Verification"), "adaptive-k");
  await user.click(screen.getByRole("button", { name: "Create Fleet Profile" }));
  expect(autosaveProfile).toHaveBeenCalledWith(
    1,
    expect.objectContaining({
      assignments: [
        expect.objectContaining({
          option_choices: { verification: "adaptive-k", projections: "stock" },
        }),
      ],
    }),
  );
});

test("selects the largest canonical profile identity and preserves its revision", async () => {
  const user = userEvent.setup();
  const lower = 2147483646;
  const upper = 2147483647;
  const revision = 2147483647;
  const definition = {
    name: "Exact",
    description: "",
    favorite: false,
    installation_policy: "exact",
    labels: {},
    assignments: [],
  };
  const existing = {
    number: upper,
    revision,
    name: "Exact",
    definition,
    assignments: [],
  } as unknown as FleetProfile;
  const autosaveProfile = vi.fn(async () => existing);
  const api = {
    profiles: vi.fn(async () => ({
      profiles: [{ ...existing, number: lower, name: "Lower" }, existing],
    })),
    autosaveProfile,
  } as unknown as ControlApi;
  render(<LibraryProfileComposer api={api} detail={detail} />);
  await user.click(screen.getByRole("button", { name: "Add to Fleet Profile" }));
  await screen.findByRole("option", { name: "Profile 2147483647 · Exact · 0 workloads" });
  await waitFor(() => expect(screen.getByLabelText("Destination")).toBeEnabled());
  await user.selectOptions(screen.getByLabelText("Destination"), "2147483647");
  await user.click(screen.getByRole("button", { name: "Add workload" }));
  expect(autosaveProfile).toHaveBeenCalledWith(
    upper,
    expect.objectContaining({ expected_revision: revision }),
  );
  expect(
    await screen.findByRole("link", { name: "Review and load profile 2147483647" }),
  ).toHaveAttribute("href", "/library/profiles?profile=2147483647");
});

const roleDetail = {
  ...detail,
  recipe: {
    ...detail.recipe,
    capabilities: ["code-generation", "chat"],
  },
} as unknown as LibraryViewRecipeDetail;

test("suggests the recipe role alias, with code following chat", async () => {
  const user = userEvent.setup();
  const autosaveProfile = vi.fn(async () => saved);
  const api = {
    profiles: vi.fn(async () => ({ profiles: [] })),
    autosaveProfile,
  } as unknown as ControlApi;
  render(
    <LibraryNodeNamesProvider names={{ [nodeId]: "Spark Alpha" }}>
      <LibraryProfileComposer api={api} detail={roleDetail} />
    </LibraryNodeNamesProvider>,
  );
  await user.click(screen.getByRole("button", { name: "Add to Fleet Profile" }));
  await user.click(screen.getByRole("button", { name: "Create Fleet Profile" }));
  expect(autosaveProfile).toHaveBeenCalledWith(
    1,
    expect.objectContaining({
      assignments: [expect.objectContaining({ assignment_name: "chat" })],
    }),
  );
});

test("deduplicates a suggested alias against the selected profile names", async () => {
  const user = userEvent.setup();
  const definition = {
    name: "Stored",
    description: "",
    favorite: false,
    installation_policy: "exact",
    labels: {},
    assignments: [
      {
        recipe_selector: "vonk-forge/other-recipe",
        spark_ids: [nodeId],
        assignment_name: "chat",
        desired_state: "running",
      },
    ],
  };
  const existing = {
    number: 2,
    revision: 3,
    name: "Stored",
    definition,
    assignments: definition.assignments,
  } as unknown as FleetProfile;
  const autosaveProfile = vi.fn(async () => existing);
  const api = {
    profiles: vi.fn(async () => ({ profiles: [existing] })),
    autosaveProfile,
  } as unknown as ControlApi;
  render(
    <LibraryNodeNamesProvider names={{ [nodeId]: "Spark Alpha" }}>
      <LibraryProfileComposer api={api} detail={roleDetail} />
    </LibraryNodeNamesProvider>,
  );
  await user.click(screen.getByRole("button", { name: "Add to Fleet Profile" }));
  await screen.findByRole("option", { name: "Profile 2 · Stored · 1 workloads" });
  await waitFor(() => expect(screen.getByLabelText("Destination")).toBeEnabled());
  await user.selectOptions(screen.getByLabelText("Destination"), "2");
  await user.click(screen.getByRole("button", { name: "Add workload" }));
  expect(autosaveProfile).toHaveBeenCalledWith(
    2,
    expect.objectContaining({
      assignments: [
        definition.assignments[0],
        expect.objectContaining({ assignment_name: "chat-2" }),
      ],
    }),
  );
});

test("omits a suggested alias for an installed-only assignment", async () => {
  const user = userEvent.setup();
  const autosaveProfile = vi.fn(async () => saved);
  const api = {
    profiles: vi.fn(async () => ({ profiles: [] })),
    autosaveProfile,
  } as unknown as ControlApi;
  render(
    <LibraryNodeNamesProvider names={{ [nodeId]: "Spark Alpha" }}>
      <LibraryProfileComposer api={api} detail={roleDetail} />
    </LibraryNodeNamesProvider>,
  );
  await user.click(screen.getByRole("button", { name: "Add to Fleet Profile" }));
  await user.selectOptions(screen.getByLabelText("Desired state"), "installed");
  await user.click(screen.getByRole("button", { name: "Create Fleet Profile" }));
  const call = autosaveProfile.mock.calls[0] as unknown as
    | [number, { assignments?: Record<string, unknown>[] }]
    | undefined;
  expect(call?.[1].assignments?.[0]).not.toHaveProperty("assignment_name");
});

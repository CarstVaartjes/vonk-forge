import { render, screen, within } from "@testing-library/react";
import type { RecipeQuickProbe as QuickProbe } from "../../api/types";
import { minimalLibraryDetail } from "../../test-fixtures/library";
import { LibraryRecipeAuthority } from "./library-recipe-detail";
import { RecipeQuickProbe } from "./library-recipe-quick-probe";

const probe: QuickProbe = {
  standard: {
    content_sha256: "a".repeat(64),
    suite: "quick-1",
    option_choices: { drafter: "dflash2" },
    measured_at: "2026-12-11T21:28:36.174553Z",
    cold_first_request_ms: 1099.1,
    lanes: [
      {
        lane: "decode-code",
        measure: {
          kind: "decode",
          output_tokens: 512,
          reasoning_tokens: 0,
          ttft_ms: 204.0,
          tokens_per_second: 98.32,
          last_token_ms: 5401.1,
          temperature: 0.0,
        },
      },
      { lane: "needle-32k", gap: "no-output" },
    ],
  },
  variants: [
    {
      non_default_choices: { drafter: "none" },
      probe: {
        content_sha256: "a".repeat(64),
        suite: "quick-1",
        option_choices: { drafter: "none" },
        measured_at: "2026-12-12T09:00:00Z",
        lanes: [
          {
            lane: "decode-code",
            measure: {
              kind: "decode",
              output_tokens: 512,
              ttft_ms: 228.8,
              tokens_per_second: 49.16,
              last_token_ms: 10490.5,
            },
          },
        ],
      },
    },
  ],
};

test("the recipe detail shows the quick probe with standard choices before variants", () => {
  const { container } = render(<RecipeQuickProbe quickProbe={probe} />);
  expect(screen.getByRole("heading", { name: "Measured by Vonk Forge" })).toBeInTheDocument();
  const results = [...container.querySelectorAll<HTMLElement>("[data-probe]")];
  expect(results.map((item) => item.dataset.probe)).toEqual(["standard", "variant"]);
  const standard = results[0]!;
  expect(within(standard).getByText("Standard choices")).toBeInTheDocument();
  expect(standard).toHaveTextContent("Probe quick-1");
  expect(standard).toHaveTextContent("98.32 tokens/s");
  expect(standard).toHaveTextContent("Not measured: no-output");
  const variant = results[1]!;
  expect(within(variant).getByText("Variant: drafter=none")).toBeInTheDocument();
  expect(variant).toHaveTextContent("49.16 tokens/s");
});

test("the recipe detail renders the quick probe only when the detail carries it", () => {
  const { unmount } = render(
    <LibraryRecipeAuthority
      api={{} as never}
      detail={{ ...minimalLibraryDetail, quick_probe: probe }}
    />,
  );
  expect(screen.getByRole("heading", { name: "Measured by Vonk Forge" })).toBeInTheDocument();
  unmount();
  render(<LibraryRecipeAuthority api={{} as never} detail={minimalLibraryDetail} />);
  expect(screen.queryByRole("heading", { name: "Measured by Vonk Forge" })).toBeNull();
});

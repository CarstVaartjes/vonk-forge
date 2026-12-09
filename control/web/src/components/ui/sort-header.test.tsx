import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { useSort } from "./sort-header";

function DiskRows() {
  const rows = [
    { name: "Higher", disk: 4000787030017 },
    { name: "Unknown", disk: null },
    { name: "Lower", disk: 4000787030016 },
  ];
  const { sorted } = useSort(rows, { key: "disk", descending: false }, { disk: (row) => row.disk });
  return (
    <ol>
      {sorted.map((row) => (
        <li key={row.name}>{row.name}</li>
      ))}
    </ol>
  );
}

test("sorts adjacent disk measurements and keeps unknown last", () => {
  render(<DiskRows />);
  expect(screen.getAllByRole("listitem").map((item) => item.textContent)).toEqual([
    "Lower",
    "Higher",
    "Unknown",
  ]);
});

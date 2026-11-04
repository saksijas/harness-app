// Review-outcome learning Task 3: Home's Review learning card.
//
// Ways it can fail, written first:
// 1. the rates are not shown per reviewer runtime;
// 2. the top withdrawn and late patterns are missing;
// 3. an empty week shows an empty card.
import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ReviewLearningCard } from "./ReviewLearningCard";
import { json, renderApp } from "../test/utils";

const brief = (total: number) => ({
  week: "2026-W45",
  start: "2026-11-02T00:00:00+00:00",
  end: "2026-11-09T00:00:00+00:00",
  counts: { total, fixed: 1, withdrawn: 1, stood: 0, late: 1 },
  conversations: 1,
  runtimes: {
    codex: { findings: 3, fp_rate: 0.3333, miss_rate: 0.3333, rounds_per_pr: 3, tokens_per_merged_pr: 1200 },
  },
  withdrawn: [{ pattern: "Minor on code", count: 1, examples: [] }],
  late: [{ pattern: "Important on code", count: 1, examples: [] }],
  note: "Instruction changes come only as crew rule proposals you approve.",
});

describe("ReviewLearningCard", () => {
  it("shows the week's rates per runtime and the top patterns", async () => {
    renderApp(<ReviewLearningCard />, { routes: { "GET /api/review/learning": () => json(brief(3)) } });
    const card = await screen.findByRole("region", { name: "Review learning" });
    expect(within(card).getByText("codex")).toBeInTheDocument();
    expect(within(card).getByText("33% false positives · 33% missed")).toBeInTheDocument();
    expect(within(card).getByText("Minor on code (1)")).toBeInTheDocument();
    expect(within(card).getByText("Important on code (1)")).toBeInTheDocument();
    expect(within(card).getByText(/crew rule proposals you approve/)).toBeInTheDocument();
  });

  it("is hidden for an empty week", async () => {
    let read = false;
    renderApp(<ReviewLearningCard />, {
      routes: {
        "GET /api/review/learning": () => {
          read = true;
          return json(brief(0));
        },
      },
    });
    await new Promise((r) => setTimeout(r, 50));
    expect(read).toBe(true);
    expect(screen.queryByRole("region", { name: "Review learning" })).toBeNull();
  });
});

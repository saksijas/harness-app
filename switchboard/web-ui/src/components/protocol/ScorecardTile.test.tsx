// 054 Task 6 (spec 2026-11-03-054 §1): Home's Scorecard tile.
//
// Ways it can fail, written first:
// 1. a row is missing or shows the wrong number (k/n, fix rounds, tokens);
// 2. a day with no merge shows 0 instead of a dash;
// 3. the tile shows while crew is off, or a failed read breaks Home.
import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { ScorecardTile } from "./ScorecardTile";
import { scorecardView } from "../../test/protocolFixtures";
import { json, renderApp } from "../../test/utils";

const row = (tile: HTMLElement, name: string) =>
  within(tile).getByText(name, { selector: "dt" }).parentElement?.querySelector("dd")?.textContent;

describe("ScorecardTile", () => {
  it("shows every row of the day", async () => {
    renderApp(<ScorecardTile />, { routes: { "GET /api/scorecard": () => json(scorecardView()) } });
    const tile = await screen.findByRole("region", { name: "Scorecard" });
    expect(within(tile).getByText("2026-11-03 UTC")).toBeInTheDocument();
    expect(row(tile, "Gate")).toBe("2/8");
    expect(row(tile, "Merged PRs")).toBe("2");
    expect(row(tile, "Fix rounds per delivery")).toBe("1.5");
    expect(row(tile, "Findings")).toBe("bug 2, pr_review_comment 1");
    expect(row(tile, "Restacks, conflicts")).toBe("1, 0");
    expect(row(tile, "Stops")).toBe("done 3, stale 1");
    expect(row(tile, "Interrupts")).toBe("4");
    expect(row(tile, "Tokens per merged PR")).toBe("120,000");
    expect(row(tile, "Time to merge")).toBe("95 min");
    expect(within(tile).getByText("Sent to crew each night at 22:30 UTC.")).toBeInTheDocument();
  });

  it("shows a dash with no merge, and when it was sent", async () => {
    const s = scorecardView({ merged: 0, fix_rounds: null, tokens_per_merged_pr: null, time_to_merge_min: null, reported_day: "2026-11-03" });
    renderApp(<ScorecardTile />, { routes: { "GET /api/scorecard": () => json(s) } });
    const tile = await screen.findByRole("region", { name: "Scorecard" });
    expect(row(tile, "Fix rounds per delivery")).toBe("–");
    expect(row(tile, "Tokens per merged PR")).toBe("–");
    expect(within(tile).getByText("Sent to crew tonight.")).toBeInTheDocument();
  });

  it("is not shown while crew is off", async () => {
    renderApp(<ScorecardTile />, { routes: { "GET /api/scorecard": () => json(scorecardView({ enabled: false })) } });
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("region", { name: "Scorecard" })).toBeNull();
  });

  it("is not shown when it cannot be read", async () => {
    renderApp(<ScorecardTile />, { routes: {} });
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("region", { name: "Scorecard" })).toBeNull();
  });
});

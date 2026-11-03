// 056 Task 6 (spec 2026-11-03-056 D8): Agents → Spend.
//
// Ways it can fail, written first:
// 1. a spender has no link to its agent or task, or a row with no price shows $0;
// 2. cache reads are counted into tokens, or rows without a price are hidden;
// 3. the week toggle does not ask for the week;
// 4. the trend is not seven days, or by role / by account is missing.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { Spend } from "./Spend";
import { spendView } from "../test/spendFixtures";
import { json, renderApp } from "../test/utils";

describe("Spend", () => {
  it("shows totals, top spenders with links, groups and the trend", async () => {
    renderApp(<Spend />, { route: "/agents/spend", routes: { "GET /api/spend": () => json(spendView()) } });
    const totals = await screen.findByRole("region", { name: "Totals" });
    expect(within(totals).getByText("$6.25")).toBeInTheDocument();
    expect(within(totals).getByText("+ 2 without a price", { exact: false })).toBeInTheDocument();
    expect(within(totals).getByText("154.0k")).toBeInTheDocument();
    expect(within(totals).getByText("Cache read (not counted)")).toBeInTheDocument();
    const top = screen.getByRole("list", { name: "Top spenders" });
    const rows = within(top).getAllByRole("listitem");
    expect(rows).toHaveLength(3);
    expect(within(rows[0] as HTMLElement).getByRole("link", { name: "Add login" })).toHaveAttribute("href", "/agents/r_build");
    expect(within(rows[0] as HTMLElement).getByRole("link", { name: "task" })).toHaveAttribute("href", "/tasks/t_1");
    expect(within(rows[0] as HTMLElement).getByText("$4.50")).toBeInTheDocument();
    expect(within(rows[1] as HTMLElement).queryByRole("link", { name: "task" })).toBeNull();
    expect(within(rows[2] as HTMLElement).getByText("no price")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "By role" })).getByText("Orchestrator")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "By account" })).getByText("claude-a")).toBeInTheDocument();
    expect(within(screen.getByRole("list", { name: "Last 7 days" })).getAllByRole("listitem")).toHaveLength(7);
  });

  it("asks for the week", async () => {
    const { calls } = renderApp(<Spend />, {
      route: "/agents/spend",
      routes: { "GET /api/spend": (_b, url) => json(spendView({ period: url?.searchParams.get("period") ?? "day" })) },
    });
    await screen.findByRole("region", { name: "Totals" });
    await userEvent.click(screen.getByRole("button", { name: "This week" }));
    expect(await screen.findByText("Week from 2026-11-04 UTC")).toBeInTheDocument();
    expect(calls.some((c) => c.path === "/api/spend?period=week")).toBe(true);
  });

  it("says when nothing was recorded", async () => {
    renderApp(<Spend />, { route: "/agents/spend", routes: { "GET /api/spend": () => json(spendView({ top: [], by_role: [], by_account: [] })) } });
    expect(await screen.findByText("No usage recorded today.")).toBeInTheDocument();
  });
});

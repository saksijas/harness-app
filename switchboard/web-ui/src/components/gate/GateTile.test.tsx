// 034 Task 6 (spec 2026-11-03-034 UI): the Gate tile on Home.
//
// Ways it can fail, written first:
// 1. k/n or "Gate passed" is wrong, or the link does not go to the Gate tab;
// 2. today's interrupts or the 7 days are missing, or a day over the target
//    is not marked;
// 3. a failed read breaks Home (the tile must disappear instead).
import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { GateTile } from "./GateTile";
import { gateView } from "../../test/gateFixtures";
import { json, renderApp } from "../../test/utils";

describe("GateTile", () => {
  it("shows k/n, today's interrupts, the week and the link", async () => {
    renderApp(<GateTile />, { routes: { "GET /api/gate": () => json(gateView()) } });
    const tile = await screen.findByRole("region", { name: "Gate" });
    expect(within(tile).getByText("Gate 1/2")).toBeInTheDocument();
    expect(within(tile).getByText(/Interrupts today/)).toHaveTextContent("Interrupts today 3 (target ≤ 5)");
    const week = within(tile).getByRole("list", { name: "Interrupts, last 7 days" });
    const days = within(week).getAllByRole("listitem");
    expect(days.map((d) => d.textContent?.replace(/^.*: /, ""))).toEqual(["0", "2", "7", "1", "0", "4", "3"]);
    expect(days[2]).toHaveAttribute("data-over");
    expect(days[1]).not.toHaveAttribute("data-over");
    expect(within(tile).getByRole("link", { name: "Open the gate" })).toHaveAttribute("href", "/?view=gate");
  });

  it("says passed when every check passed", async () => {
    renderApp(<GateTile />, { routes: { "GET /api/gate": () => json(gateView({ passed: 2, passes: true })) } });
    expect(await screen.findByText("Gate passed")).toBeInTheDocument();
  });

  it("is not shown when the gate cannot be read", async () => {
    renderApp(<GateTile />, { routes: {} });
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("region", { name: "Gate" })).toBeNull();
  });
});

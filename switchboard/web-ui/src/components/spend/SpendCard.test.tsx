// 056 Task 6 (spec 2026-11-03-056 D10, D12): Home's Spend card.
//
// Ways it can fail, written first:
// 1. today and the week are not shown against their caps (or "no cap");
// 2. a hold is not shown, or Lift does not call /api/spend/lift;
// 3. the mode switch does not post the mode, or "Use config" posts null;
// 4. a failed read breaks Home.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { SpendCard } from "./SpendCard";
import { spendControls } from "../../test/spendFixtures";
import { json, renderApp } from "../../test/utils";

const row = (card: HTMLElement, name: string) =>
  within(card).getByText(name, { selector: "dt" }).parentElement?.querySelector("dd")?.textContent;

describe("SpendCard", () => {
  it("shows spend against the caps and the mode", async () => {
    renderApp(<SpendCard />, { routes: { "GET /api/spend/controls": () => json(spendControls()) } });
    const card = await screen.findByRole("region", { name: "Spend" });
    expect(within(card).getByText("$6.25 of $10.00")).toBeInTheDocument();
    expect(within(card).getByText("$19.75 · no cap")).toBeInTheDocument();
    // 086 T6: a bar where a cap exists, none where it is off
    expect(within(card).getByRole("meter", { name: "Today" })).toHaveAttribute("aria-valuemax", "10");
    expect(within(card).queryByRole("meter", { name: "This week" })).toBeNull();
    expect(within(card).getByRole("radio", { name: "Normal" })).toBeChecked();
    expect(within(card).getByText(/From config\./)).toBeInTheDocument();
    expect(within(card).getByRole("link", { name: "Who spent it" })).toHaveAttribute("href", "/agents/spend");
    expect(within(card).queryByRole("button", { name: "Lift" })).toBeNull();
  });

  // 057 D7: the orchestrator's task wakes today
  it("counts the orchestrator's wakes, their average and the ones saved", async () => {
    renderApp(<SpendCard />, { routes: { "GET /api/spend/controls": () => json(spendControls()) } });
    const card = await screen.findByRole("region", { name: "Spend" });
    expect(row(card, "Orchestrator wakes")).toBe("12 · $0.12 each · 9 coalesced, 31 skipped");
  });

  it("leaves the wakes out when the server sends none", async () => {
    renderApp(<SpendCard />, { routes: { "GET /api/spend/controls": () => json(spendControls({ wakes: null })) } });
    const card = await screen.findByRole("region", { name: "Spend" });
    expect(within(card).queryByText("Orchestrator wakes")).toBeNull();
  });

  it("switches the mode and goes back to config", async () => {
    const { calls } = renderApp(<SpendCard />, {
      routes: {
        "GET /api/spend/controls": () => json(spendControls()),
        "POST /api/spend/mode": (b) => {
          const mode = (b as { mode: string | null }).mode;
          return json(spendControls({ mode: mode ?? "normal", mode_source: mode ? "home" : "config" }));
        },
      },
    });
    const card = await screen.findByRole("region", { name: "Spend" });
    await userEvent.click(within(card).getByRole("radio", { name: "Frugal" }));
    expect(await within(card).findByText(/cheaper model/)).toBeInTheDocument();
    await userEvent.click(within(card).getByRole("button", { name: "Use config" }));
    const posts = calls.filter((c) => c.path === "/api/spend/mode").map((c) => c.body);
    expect(posts).toEqual([{ mode: "frugal" }, { mode: null }]);
  });

  it("shows a hold and lifts it", async () => {
    const hold = { kind: "daily", period: "2026-11-04", used: 11, cap: 10, at: "2026-11-04T12:00:00+00:00", drained: true };
    const { calls } = renderApp(<SpendCard />, {
      routes: {
        "GET /api/spend/controls": () => json(spendControls({ hold })),
        "POST /api/spend/lift": () => json(spendControls({ note: "undrained" })),
      },
    });
    const card = await screen.findByRole("region", { name: "Spend" });
    expect(within(card).getByRole("status")).toHaveTextContent("Daily spend cap $10.00 reached ($11.00). crew is drained");
    await userEvent.click(within(card).getByRole("button", { name: "Lift" }));
    expect(await within(card).findByText("undrained")).toBeInTheDocument();
    expect(calls.some((c) => c.method === "POST" && c.path === "/api/spend/lift")).toBe(true);
    expect(within(card).queryByRole("button", { name: "Lift" })).toBeNull();
  });

  it("is not shown when it cannot be read", async () => {
    renderApp(<SpendCard />, { routes: {} });
    await new Promise((r) => setTimeout(r, 50));
    expect(screen.queryByRole("region", { name: "Spend" })).toBeNull();
  });
});

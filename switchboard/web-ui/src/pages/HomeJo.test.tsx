/*
 * 083 T4: Home in the Jo look, inbox first.
 *
 * Ways it can fail, written before the page:
 * 1. a StatCard is missing, shows the wrong count, or does not link to its list;
 * 2. Needs you is not ranked: plan gates, then questions and permissions, then
 *    failed checks, then PRs ready, then the rest (the order of the API is kept
 *    inside a rank);
 * 3. a row has no primary action;
 * 4. the board failing to load blanks the page without a Retry, or the Retry
 *    does not load it again;
 * 5. Spent today fails or is slow and takes the other cards down with it;
 * 6. the shell does not say the stream dropped (StaleBanner);
 * 7. an in-flow box-shadow is left in the CSS files Home owns.
 */
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { App } from "../App";
import { rankNeedsYou } from "../lib/needsYouRank";
import { board, boardCard } from "../test/fixtures";
import { json, latestSource, mockMatchMedia, renderApp } from "../test/utils";

const act1 = (id: string, action: string, over = {}) =>
  boardCard({
    task_id: id, title: id, state: "needs_you", dot: "attention",
    primary: { label: "Go", action: action as never, href: `/tasks/${id}`, question_id: null, item_key: null },
    ...over,
  });
const pr = act1("t_pr", "open_pr", { primary: { label: "Open PR", action: "open_pr", href: "https://github.com/o/r/pull/1", question_id: null, item_key: null } });
const failed = act1("t_fail", "open", { dot: "danger" });
const ask = act1("t_ask", "answer");
const gate = act1("t_gate", "approve");
const perm = act1("t_perm", "allow_push");
const other = act1("t_other", "open");
const running = boardCard({ task_id: "t_run", title: "t_run" });
const snoozed = boardCard({ task_id: "t_snz", title: "t_snz", waiting_until: "2026-11-20T09:00:00Z" });

describe("rankNeedsYou", () => {
  it("orders gates, questions and permissions, failed checks, PRs, the rest; keeps API order inside a rank", () => {
    const ids = rankNeedsYou([pr, other, failed, perm, ask, gate]).map((c) => c.task_id);
    expect(ids).toEqual(["t_gate", "t_perm", "t_ask", "t_fail", "t_pr", "t_other"]);
  });
  it("does not change its input", () => {
    const list = [pr, gate];
    rankNeedsYou(list);
    expect(list.map((c) => c.task_id)).toEqual(["t_pr", "t_gate"]);
  });
});

describe("Home in the Jo look (083 T4)", () => {
  it("opens with four StatCards, each a link to its list", async () => {
    mockMatchMedia(true);
    renderApp(<App />, {
      route: "/",
      boardCards: [pr, gate, running, snoozed],
      routes: { "GET /api/spend/controls": () => json({ today_usd: 4.5, week_usd: 9, daily_usd: 0, weekly_usd: 0, mode: "normal", hold: null }) },
    });
    const stats = await screen.findByRole("group", { name: "Overview" });
    const card = (label: string) => within(stats).getByText(label).closest("a, button")!;
    expect(card("Needs you")).toHaveTextContent("2");
    expect(card("Working")).toHaveTextContent("2");
    expect(card("Working")).toHaveAttribute("href", "/tasks?view=moving");
    expect(card("Waiting")).toHaveTextContent("1");
    expect(card("Waiting")).toHaveAttribute("href", "/tasks?view=snoozed");
    await within(stats).findByText("$4.50");
    expect(card("Spent today")).toHaveAttribute("href", "/agents/spend");
  });

  it("Needs you is ranked and every row has one primary action", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/", boardCards: [pr, other, failed, ask, gate] });
    const region = await screen.findByRole("region", { name: "Needs you" });
    const rows = within(region).getAllByRole("article");
    expect(rows.map((r) => r.getAttribute("aria-label") ?? within(r).getByRole("link", { name: /t_/ }).textContent)).toEqual([
      "t_gate", "t_ask", "t_fail", "t_pr", "t_other",
    ]);
    for (const row of rows) expect(row.querySelectorAll(".card-actions .button-primary")).toHaveLength(1);
  });

  it("Spent today failing leaves the other cards and shows a dash", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/", boardCards: [gate], routes: { "GET /api/spend/controls": () => json({ detail: "boom" }, 500) } });
    const stats = await screen.findByRole("group", { name: "Overview" });
    expect(within(stats).getByText("Spent today").closest("a")).toHaveTextContent("—");
    expect(within(stats).getByText("Needs you").closest("button, a")).toHaveTextContent("1");
  });

  it("a board that never loaded is an EmptyState with Retry, and Retry loads it", async () => {
    mockMatchMedia(true);
    let fail = true;
    renderApp(<App />, {
      route: "/",
      routes: { "GET /api/board": () => (fail ? json({ detail: "boom" }, 500) : json(board([gate]))) },
    });
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(screen.getByRole("heading", { name: "Home did not load" })).toBeInTheDocument();
    fail = false;
    await userEvent.click(retry);
    expect(await screen.findByRole("region", { name: "Needs you" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Home did not load" })).toBeNull();
  });
});

describe("the shell's StaleBanner (083 T4)", () => {
  it("shows the shared banner when a live stream drops", async () => {
    renderApp(<App />, { route: "/" });
    await screen.findByRole("navigation", { name: "Main" });
    act(() => latestSource().open());
    expect(document.querySelector(".ui-stale")).toBeNull();
    act(() => latestSource().fail(false));
    expect(await screen.findByText("Reconnecting…")).toBeInTheDocument();
    expect(document.querySelector(".ui-stale")).not.toBeNull();
  });
});

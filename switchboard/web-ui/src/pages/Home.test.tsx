/*
 * Pair Task 17: Home is a board of task cards (GET /api/board).
 *
 * Ways it can fail, written before the page:
 * 1. a column missing, or Idle shown by default (or not after Show idle, or
 *    the choice forgotten on the next visit);
 * 2. a Working or Idle card tinted;
 * 3. the phone shows columns side by side instead of stacked sections, or a
 *    section without its count;
 * 4. no focus reported on a task page (Telegram pushes what the operator is
 *    looking at), or the focus kept while the tab is hidden;
 * 5. a failed refresh blanks the board;
 * 6. the intake rows (From Linear) leave Needs you or its count;
 * 7. j/k and Enter do not reach a card's primary action;
 * 8. a Restore or an Undo that fails says nothing (fix round 1).
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { toast } from "sonner";
import { board, boardCard, inboxItem, linearIssue } from "../test/fixtures";
import { json, latestSource, mockMatchMedia, renderApp } from "../test/utils";

// sonner captures the pointer on a toast; jsdom has no pointer capture
beforeAll(() => {
  Element.prototype.setPointerCapture ??= () => {};
  Element.prototype.releasePointerCapture ??= () => {};
});
afterEach(() => {
  toast.dismiss();
  vi.unstubAllGlobals();
  try {
    localStorage.clear();
  } catch {
    // no storage
  }
});

const approve = boardCard({
  task_id: "t_gate", title: "Add login", state: "needs_you", dot: "attention",
  preview: "Add a login page.", preview_kind: "question",
  primary: { label: "Approve", action: "approve", href: "/tasks/t_gate/plan", question_id: "q_1", item_key: "question:q_1" },
});
const building = boardCard({ task_id: "t_build", title: "Build the export", step: { label: "Build", cycle: 2 } });
const merged = boardCard({ task_id: "t_done", title: "Ship the invoice", state: "done", dot: "success", unread: true });
const draft = boardCard({
  task_id: "t_draft", title: "Tidy the README", state: "idle", dot: "neutral",
  primary: { label: "Start", action: "start", href: "/tasks/t_draft", question_id: null, item_key: null },
});
const cards = [approve, building, merged, draft];
const regions = () => within(screen.getByRole("main")).getAllByRole("region").map((r) => r.getAttribute("aria-label"));

describe("Home as a board (Pair Task 17)", () => {
  it("shows Needs you, Working and Done; Idle only after Show idle", async () => {
    mockMatchMedia(true);
    const { calls, unmount } = renderApp(<App />, { route: "/", boardCards: cards });
    await screen.findByRole("article", { name: "Add login" });
    expect(regions()).toEqual(["Needs you", "Working", "Done", "Capacity"]);
    expect(calls.some((c) => c.path === "/api/board?idle=false")).toBe(true);
    const toggle = screen.getByRole("button", { name: "Show idle" });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    expect(screen.queryByRole("article", { name: "Tidy the README" })).toBeNull();
    await userEvent.click(toggle);
    const idle = await screen.findByRole("region", { name: "Idle" });
    expect(within(idle).getByRole("article", { name: "Tidy the README" })).toBeInTheDocument();
    expect(within(idle).getByRole("heading", { name: /Idle/ })).toHaveTextContent("Idle · 1");
    expect(screen.getByRole("button", { name: "Show idle" })).toHaveAttribute("aria-pressed", "true");
    unmount();
    // 1. remembered for the next visit
    renderApp(<App />, { route: "/", boardCards: cards });
    expect(await screen.findByRole("region", { name: "Idle" })).toBeInTheDocument();
  });

  it("Show idle works when storage throws", async () => {
    mockMatchMedia(true);
    vi.stubGlobal("localStorage", {
      getItem: () => { throw new Error("denied"); },
      setItem: () => { throw new Error("denied"); },
      clear: () => {},
    });
    renderApp(<App />, { route: "/", boardCards: cards });
    await userEvent.click(await screen.findByRole("button", { name: "Show idle" }));
    expect(await screen.findByRole("region", { name: "Idle" })).toBeInTheDocument();
  });

  it("tints only Needs you and Done cards", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/", boardCards: cards });
    await userEvent.click(await screen.findByRole("button", { name: "Show idle" }));
    await screen.findByRole("article", { name: "Tidy the README" });
    expect(screen.getByRole("article", { name: "Add login" })).toHaveAttribute("data-tint", "attention");
    expect(screen.getByRole("article", { name: "Ship the invoice" })).toHaveAttribute("data-tint", "success");
    expect(screen.getByRole("article", { name: "Build the export" })).not.toHaveAttribute("data-tint");
    expect(screen.getByRole("article", { name: "Tidy the README" })).not.toHaveAttribute("data-tint");
    // one primary each; the unread dot on the merged card
    const needs = screen.getByRole("region", { name: "Needs you" });
    expect(within(needs).getByRole("link", { name: "Approve" })).toHaveAttribute("href", "/tasks/t_gate/plan");
    expect(within(screen.getByRole("article", { name: "Ship the invoice" })).getByRole("img", { name: "Unread" })).toBeInTheDocument();
  });

  it("stacks the columns as sections with counts on a phone", async () => {
    mockMatchMedia(false);
    const { container } = renderApp(<App />, { route: "/", boardCards: cards });
    await screen.findByRole("article", { name: "Add login" });
    expect(container.querySelector(".board")).toHaveAttribute("data-layout", "stacked");
    for (const [name, n] of [["Needs you", 1], ["Working", 1], ["Done", 1]] as const) {
      const region = screen.getByRole("region", { name });
      expect(within(region).getByRole("heading", { level: 2, name: new RegExp(name) })).toHaveTextContent(`${name} · ${n}`);
    }
    expect(screen.queryByText(/j\/k/)).toBeNull(); // no single-key hint on a phone
  });

  it("reports focus on a task page and clears it when hidden", async () => {
    mockMatchMedia(true);
    const { calls } = renderApp(<App />, { route: "/tasks/t_build", boardCards: cards });
    const focus = () => calls.filter((c) => c.method === "POST" && c.path === "/api/focus").map((c) => c.body);
    expect(focus()).toEqual([]); // no stream yet: nothing to name
    act(() => latestSource().dispatch("hello", JSON.stringify({ stream_id: "st_1" })));
    await waitFor(() => expect(focus()).toEqual([{ stream_id: "st_1", task_id: "t_build" }]));
    Object.defineProperty(document, "visibilityState", { value: "hidden", configurable: true });
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    await waitFor(() => expect(focus().at(-1)).toEqual({ stream_id: "st_1", task_id: null }));
    Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
    act(() => void document.dispatchEvent(new Event("visibilitychange")));
    await waitFor(() => expect(focus().at(-1)).toEqual({ stream_id: "st_1", task_id: "t_build" }));
  });

  it("reports no task on Home, and the new stream's id after a reconnect", async () => {
    mockMatchMedia(true);
    const { calls } = renderApp(<App />, { route: "/", boardCards: cards });
    const focus = () => calls.filter((c) => c.method === "POST" && c.path === "/api/focus").map((c) => c.body);
    act(() => latestSource().dispatch("hello", JSON.stringify({ stream_id: "st_1" })));
    await waitFor(() => expect(focus()).toEqual([{ stream_id: "st_1", task_id: null }]));
    await userEvent.click(await screen.findByRole("link", { name: "Build the export" }));
    await waitFor(() => expect(focus().at(-1)).toEqual({ stream_id: "st_1", task_id: "t_build" }));
    act(() => latestSource().dispatch("hello", JSON.stringify({ stream_id: "st_2" })));
    await waitFor(() => expect(focus().at(-1)).toEqual({ stream_id: "st_2", task_id: "t_build" }));
  });

  it("a failed refresh keeps the board under a notice with Retry", async () => {
    mockMatchMedia(true);
    let fail = false;
    const { client } = renderApp(<App />, {
      route: "/",
      routes: { "GET /api/board": () => (fail ? json({ detail: "boom" }, 500) : json(board(cards))) },
    });
    await screen.findByRole("article", { name: "Add login" });
    fail = true;
    await act(() => client.refetchQueries({ queryKey: ["board"] }));
    expect(await screen.findByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.getByRole("article", { name: "Add login" })).toBeInTheDocument();
  });

  it("Needs you keeps the From Linear rows and counts them", async () => {
    mockMatchMedia(true);
    renderApp(<App />, {
      route: "/",
      boardCards: cards,
      routes: {
        "GET /api/linear/issues": () =>
          json([linearIssue(), linearIssue({ issue_id: "uuid-2", identifier: "ENG-2", title: "Second" })]),
      },
    });
    const needs = await screen.findByRole("region", { name: "Needs you" });
    expect(await within(needs).findByRole("region", { name: "From Linear" })).toBeInTheDocument();
    await waitFor(() => expect(within(needs).getByRole("heading", { name: /^Needs you/ })).toHaveTextContent("Needs you · 3"));
  });

  it("j/k select a card and Enter runs its primary action", async () => {
    mockMatchMedia(true);
    const { router } = renderApp(<App />, { route: "/", boardCards: cards });
    await screen.findByRole("article", { name: "Add login" });
    await userEvent.keyboard("j");
    expect(screen.getByRole("article", { name: "Add login" })).toHaveAttribute("data-selected", "true");
    await userEvent.keyboard("j");
    expect(screen.getByRole("article", { name: "Build the export" })).toHaveAttribute("data-selected", "true");
    await userEvent.keyboard("k{Enter}");
    await waitFor(() => expect(router.location.pathname).toBe("/tasks/t_gate/plan"));
  });

  // gate: arriving by the Home tab leaves the focus on that link; Enter
  // must still run the selected card's action, not follow the tab again.
  it("Enter runs the selected card's action after the Home tab was clicked", async () => {
    mockMatchMedia(true);
    const { router } = renderApp(<App />, { route: "/", boardCards: cards });
    await screen.findByRole("article", { name: "Add login" });
    await userEvent.click(within(screen.getByRole("navigation", { name: "Main" })).getByRole("link", { name: /^Inbox/ }));
    await userEvent.keyboard("j{Enter}");
    await waitFor(() => expect(router.location.pathname).toBe("/tasks/t_gate/plan"));
  });

  it("the Capacity strip sits below the board", async () => {
    mockMatchMedia(true);
    const cap = {
      alias: "claude-a", runtime: "claude", state: "ready", cooldown_until: null, usage_age_s: 0,
      windows: [{ kind: "session", used_percent: 46, resets_at: null, age_s: 0 }],
    };
    renderApp(<App />, { route: "/", routes: { "GET /api/board": () => json(board(cards, false, [cap])) } });
    const capacity = await screen.findByRole("region", { name: "Capacity" });
    expect(capacity).toHaveTextContent("claude-a");
    expect(capacity).toHaveTextContent("54% left");
    expect(regions().at(-1)).toBe("Capacity");
  });

  // fix round 1: a failed restore is told, never swallowed
  it("a failed Restore in Cleared items says why in its row", async () => {
    mockMatchMedia(true);
    const cleared = inboxItem({
      key: "delivery:t_1", kind: "delivery", section: "ready", title: "PR ready: Fix docs drift",
      detail: "", primary: "Review", href: "/tasks/t_1", role: null, run_id: null, question_id: null,
    });
    renderApp(<App />, {
      route: "/",
      boardCards: cards,
      routes: {
        "GET /api/inbox/items": (_body, url) =>
          json(url.searchParams.get("cleared") === "true" ? { items: [cleared], needs_you: 0 } : { items: [], needs_you: 0 }),
        [`POST /api/inbox/items/${encodeURIComponent("delivery:t_1")}/restore`]: () => json({ detail: "The store is busy." }, 500),
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "Cleared items" }));
    const list = await screen.findByRole("region", { name: "Cleared in the last 7 days" });
    await userEvent.click(await within(list).findByRole("button", { name: "Restore" }));
    expect(await within(list).findByRole("alert")).toHaveTextContent("The store is busy.");
  });

  it("a failed Undo of a card's snooze says so", async () => {
    mockMatchMedia(true);
    const asks = boardCard({
      ...approve,
      menu: [
        ...approve.menu,
        { label: "Snooze 1 hour", action: "snooze", href: null, question_id: null, item_key: "question:q_1" },
      ],
    });
    renderApp(<App />, {
      route: "/",
      boardCards: [asks],
      routes: {
        "POST /api/inbox/items/question%3Aq_1/snooze": () => json({ until: "2026-10-01T13:00:00+00:00" }),
        "POST /api/inbox/items/question%3Aq_1/restore": () => json({ detail: "The store is busy." }, 500),
      },
    });
    await userEvent.click(await screen.findByRole("button", { name: "More actions for Add login" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Snooze 1 hour" }));
    await userEvent.click(await screen.findByRole("button", { name: "Undo" }));
    expect(await screen.findByText("Could not undo: The store is busy.")).toBeInTheDocument();
  });
});

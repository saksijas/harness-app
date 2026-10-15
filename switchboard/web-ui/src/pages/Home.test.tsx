/*
 * P2e Task 5: Home answers four questions (UI review §1.2, §3.4, §3.5).
 *
 * Ways it can fail, written before the page:
 * 1. a section is missing or out of order (Needs you, Moving, Ready, then
 *    capacity), or a needs-you card has no button;
 * 2. an empty Home is blank instead of saying "Nothing needs you" with a way
 *    to start a task;
 * 3. a failed refetch blanks the page instead of keeping the data under a
 *    notice with Retry;
 * 4. a capacity-blocked task has no way forward (Ruling R6: "See accounts");
 * 5. a PR link that is not https is followed;
 * 6. the crew panel is missing from Home's right column on desktop.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { keys } from "../api/queries";
import type { Home } from "../api/types";
import { home, inboxItem, linearIssue, prLine, tasks } from "../test/fixtures";
import { json, mockMatchMedia, renderApp } from "../test/utils";

beforeAll(() => {
  Element.prototype.setPointerCapture ??= () => {};
  Element.prototype.releasePointerCapture ??= () => {};
});
afterEach(() => {
  toast.dismiss();
  vi.unstubAllGlobals();
});

const gate = inboxItem({
  key: "question:q_gate", kind: "question", title: "A plan is ready for your approval",
  detail: "Invoice export", href: "/questions/q_gate", primary: "Answer", role: null, task_id: "t_gate",
});
const cap: Home["capacity"][number] = {
  alias: "claude-a", runtime: "claude", state: "ready", cooldown_until: null, usage_age_s: 0,
  windows: [{ kind: "session", used_percent: 46, resets_at: null, age_s: 0 }],
};
const full = {
  moving: [tasks.building, tasks.capacity],
  ready: [{ task: tasks.delivered, pr: prLine() }],
  capacity: [cap],
  counts: { needs_you: 1, moving: 2, ready: 1, snoozed: 0, done: 4 },
};

describe("Home (P2e Task 5)", () => {
  it("answers the four questions in order", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/", inboxItems: [gate], home: full });
    expect(await screen.findByRole("heading", { level: 1, name: "Home" })).toBeInTheDocument();
    const main = screen.getByRole("main");
    await within(main).findByText("A plan is ready for your approval");
    const regions = within(main).getAllByRole("region").map((r) => r.getAttribute("aria-label"));
    expect(regions).toEqual(["Needs you", "Moving", "Ready", "Capacity"]);
    // 1. what needs me: one button each
    const needs = screen.getByRole("region", { name: "Needs you" });
    expect(within(needs).getByRole("heading", { name: /Needs you/ })).toHaveTextContent("Needs you · 1");
    // fix round 1 (R2): a DecisionCard with one primary button
    expect(within(needs).getByRole("article", { name: "Question" })).toBeInTheDocument();
    expect(within(needs).getByRole("button", { name: "Answer" })).toHaveClass("primary");
    // 2. what's moving: pill, stepper, sentence; all tasks link
    const moving = screen.getByRole("region", { name: "Moving" });
    const row = within(moving).getByText("Search filters").closest("li")!;
    expect(within(row).getByRole("list", { name: "Stages" })).toBeInTheDocument();
    expect(row).toHaveTextContent("Builder is making the change.");
    expect(within(moving).getByRole("link", { name: /All tasks/ })).toHaveAttribute("href", "/tasks?view=moving");
    // fail mode 4 (R6): waiting for an account says where to look
    const blocked = within(moving).getByText("Login bug").closest("li")!;
    expect(within(blocked).getByRole("link", { name: "See accounts" })).toHaveAttribute("href", "/settings/accounts");
    // 3. what's ready: the PR row
    const ready = screen.getByRole("region", { name: "Ready" });
    expect(within(ready).getByRole("link", { name: "Invoice CSV" })).toHaveAttribute("href", "/tasks/t_pr");
    expect(ready).toHaveTextContent("#412");
    expect(ready).toHaveTextContent("3 of 3 passed");
    expect(within(ready).getByRole("link", { name: "Open octo/app#412 on GitHub" })).toHaveAttribute(
      "href",
      "https://github.com/octo/app/pull/412",
    );
    // 4. capacity
    const capacity = screen.getByRole("region", { name: "Capacity" });
    expect(capacity).toHaveTextContent("claude-a");
    expect(capacity).toHaveTextContent("54% left");
  });

  it("an empty Home says nothing needs you and offers a new task", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/", home: { moving: [tasks.building], counts: { needs_you: 0, moving: 3, ready: 0, snoozed: 0, done: 0 } } });
    expect(await screen.findByRole("heading", { name: "Nothing needs you." })).toBeInTheDocument();
    expect(screen.getByText("3 tasks are moving.")).toBeInTheDocument();
    const region = screen.getByRole("region", { name: "Needs you" });
    await userEvent.click(within(region).getByRole("button", { name: "New task" }));
    expect(await screen.findByRole("dialog", { name: "New task" })).toBeInTheDocument();
  });

  it("a failed refresh keeps the data under a notice with Retry", async () => {
    mockMatchMedia(false);
    let broken = false;
    const { client } = renderApp(<App />, {
      route: "/",
      inboxItems: [gate],
      routes: {
        "GET /api/home": () =>
          broken ? json({ detail: "The server is busy." }, 503) : json(home(full, [gate])),
      },
    });
    await screen.findByText("A plan is ready for your approval");
    broken = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: keys.home });
    });
    const notice = await screen.findByRole("alert");
    expect(notice).toHaveTextContent("The server is busy.");
    expect(screen.getByText("A plan is ready for your approval")).toBeInTheDocument();
    expect(screen.getByText("Search filters")).toBeInTheDocument();
    broken = false;
    await userEvent.click(within(notice).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });

  // fix round 1: a task that needs you with no Inbox item (a PR's failing
  // checks) is under Needs you too, counted, with its one action.
  it("a task that needs you without an Inbox item is listed and counted", async () => {
    mockMatchMedia(false);
    const failing = {
      ...tasks.delivered,
      stage: { ...tasks.delivered.stage!, reason: "checks_failing" as const, states: { ...tasks.delivered.stage!.states, pr: "failed" as const } },
    };
    renderApp(<App />, {
      route: "/", inboxItems: [gate],
      home: { ...full, ready: [], needs_you_tasks: [failing], counts: { ...full.counts, needs_you: 2 } },
    });
    const needs = await screen.findByRole("region", { name: "Needs you" });
    await within(needs).findByText("Invoice CSV");
    expect(within(needs).getByRole("heading", { name: /Needs you/ })).toHaveTextContent("Needs you · 2");
    const row = within(needs).getByText("Invoice CSV").closest("li")!;
    expect(row).toHaveTextContent("its checks are failing");
    expect(within(row).getByRole("link", { name: "Open on GitHub" })).toBeInTheDocument();
  });

  it("a PR link that is not https is shown as text", async () => {
    mockMatchMedia(false);
    renderApp(<App />, { route: "/", home: { ...full, ready: [{ task: tasks.delivered, pr: prLine({ url: "javascript:alert(1)" }) }] } });
    const ready = await screen.findByRole("region", { name: "Ready" });
    expect(within(ready).queryByRole("link", { name: /on GitHub/ })).toBeNull();
    expect(ready).toHaveTextContent("#412");
  });

  it("snoozes a needs-you card from its button", async () => {
    mockMatchMedia(false);
    const { calls } = renderApp(<App />, {
      route: "/", inboxItems: [gate], home: full,
      routes: { [`POST /api/inbox/items/${encodeURIComponent("question:q_gate")}/snooze`]: () => json({ until: "2026-10-01T13:00:00+00:00" }) },
    });
    const row = (await screen.findByText("A plan is ready for your approval")).closest("li")!;
    await userEvent.click(within(row).getByRole("button", { name: "Snooze 1 hour" }));
    await waitFor(() =>
      expect(calls.some((c) => c.method === "POST" && c.path.endsWith("/snooze"))).toBe(true),
    );
    expect(await screen.findByText(/^Snoozed until/)).toBeInTheDocument();
  });

  it("desktop: the crew sits in Home's right column with capacity, and New task is in the header", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/", inboxItems: [gate], home: full });
    const crew = await screen.findByRole("complementary", { name: "Crew" });
    expect(crew).toBeInTheDocument();
    expect(await screen.findByRole("region", { name: "Capacity" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New task" })).toBeInTheDocument();
  });

  // P2e final fix: the count leaves out the "From Linear" rows it lists.
  it("Needs you counts every row it lists, the From Linear rows too", async () => {
    mockMatchMedia(false);
    renderApp(<App />, {
      route: "/",
      inboxItems: [gate],
      home: full,
      routes: {
        "GET /api/linear/issues": () =>
          json([linearIssue(), linearIssue({ issue_id: "uuid-2", identifier: "ENG-2", title: "Second" })]),
      },
    });
    const needs = await screen.findByRole("region", { name: "Needs you" });
    const linear = await within(needs).findByRole("region", { name: "From Linear" });
    const shown =
      within(needs).getAllByRole("article").length + within(linear).getAllByRole("listitem").length;
    expect(shown).toBe(3);
    await waitFor(() =>
      expect(within(needs).getByRole("heading", { name: /Needs you/ })).toHaveTextContent("Needs you · 3"),
    );
  });

  // P2c Task 7: an implement helper's proposal is a decision with Start and Dismiss
  it("shows a pending proposal as a decision card with Start and Dismiss", async () => {
    mockMatchMedia(false);
    const proposal = inboxItem({
      key: "proposal:h_bbbbbbbbbbbb", kind: "proposal", title: "A separate task is proposed",
      detail: "Implement for Queue fix", href: "/tasks/t_draft", primary: "Start", role: null,
      run_id: null, question_id: null, task_id: "t_draft",
    });
    renderApp(<App />, { route: "/", inboxItems: [proposal], home: full });
    const needs = await screen.findByRole("region", { name: "Needs you" });
    const card = await within(needs).findByRole("article", { name: "Task draft" });
    expect(within(card).getByRole("heading", { name: "A separate task is proposed" })).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: "Start" })).toHaveClass("primary");
    expect(within(card).getByRole("button", { name: "Dismiss" })).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: "Answer" })).toBeNull();
  });
  // end P2c Task 7
});

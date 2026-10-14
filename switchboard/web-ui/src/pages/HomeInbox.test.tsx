/*
 * The one Inbox page (repolish Task 15, spec §12.3, R5, R6, R17).
 *
 * Failure modes, written before the page:
 * 1. A vertical scroll that starts with a little horizontal drift snoozes a
 *    row (useSwipe.test.ts).
 * 2. After a clear, the selection jumps to whatever slid into the index (the
 *    selection is the key).
 * 3. A 404 on snooze (the item went away in another tab) shows an error toast.
 * 4. Undo after the toast timed out does nothing visible (U still restores).
 * 5. The badge and the document title disagree with the list
 *    (AppShell.test.tsx: both read `overview.needs_you`).
 * 6. The list answers something (it only links; a and d send nothing).
 * 7. Clear is offered on an item the operator still owes.
 *
 * Ported from InboxGroups.test.tsx (the old <Inbox> groups, Ruling C13): see
 * the "ported" tests below; the grouping rules themselves (a failed run with a
 * failure question shows once, idle runs only when nothing is pending) moved
 * to the server and are tested in tests/test_inbox*.py.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import type { InboxItem } from "../api/types";
import { event, inboxItem as item, linearIssue } from "../test/fixtures";
import { json, latestSource, mockMatchMedia, renderApp } from "../test/utils";
import { ringOfKind, snoozeChoices } from "../components/InboxList";

// sonner keeps its toasts in a module store: each test starts with none.
// jsdom has no pointer capture (sonner captures on a toast's pointerdown).
beforeAll(() => {
  Element.prototype.setPointerCapture ??= () => {};
  Element.prototype.releasePointerCapture ??= () => {};
});
afterEach(() => {
  toast.dismiss();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const enc = (key: string) => encodeURIComponent(key);
const posts = (calls: { method: string; path: string }[]) =>
  calls.filter((c) => c.method === "POST").map((c) => c.path);

const question = item({ key: "question:q_1", title: "Builder has a question", detail: "Fix the README" });
const delivery = item({
  key: "delivery:t_1", kind: "delivery", section: "ready", title: "PR ready: Fix docs drift",
  detail: "", primary: "Review", href: "/tasks/t_1", role: null, run_id: null, question_id: null,
});

describe("Inbox page (repolish Task 15)", () => {
  it("sections in order with titles and the primary button", async () => {
    renderApp(<App />, { route: "/", inboxItems: [
      item({ key: "approval:q_1", kind: "approval", section: "needs_you", title: "Builder wants to run a command", primary: "Answer", href: "/questions/q_1" }),
      item({ key: "delivery:t_1", kind: "delivery", section: "ready", title: "PR ready: Fix docs drift", primary: "Review", href: "/tasks/t_1" }),
      item({ key: "paused:r_1", kind: "paused", section: "heads_up", title: "Builder is paused until its usage limit resets", primary: null, href: "/runs/r_1" }),
    ] });
    const main = await screen.findByRole("main");
    await within(main).findByText("Builder wants to run a command");
    const regions = within(main).getAllByRole("region");
    expect(regions.map((r) => r.getAttribute("aria-label"))).toEqual(["Needs you", "Moving", "Ready", "Capacity"]); // P2e Task 5: Home
    // P2e Task 5 fix round 1 (R2): a needs-you item is a DecisionCard whose primary button opens it
    const needs = screen.getByRole("region", { name: "Needs you" });
    expect(within(needs).getByRole("article", { name: "Approval request" })).toBeInTheDocument();
    expect(within(needs).getByRole("button", { name: "Answer" })).toHaveClass("primary");
    expect(screen.getByRole("link", { name: "Review" })).toHaveAttribute("href", "/tasks/t_1");
    // The title opens the item too (a row without a primary button still opens).
    expect(screen.getByRole("link", { name: "Builder is paused until its usage limit resets" })).toHaveAttribute("href", "/runs/r_1");
    // ring from the kind, never colour alone
    const heads = screen.getByRole("region", { name: "Ready" }); // P2e Task 5: heads-up items sit under Ready
    expect(within(heads).getByRole("img", { name: "Quiet for a while" })).toBeInTheDocument();
  });

  it("a row reads title, then detail · relative time; the avatar is the role initial", async () => {
    renderApp(<App />, { route: "/", inboxItems: [question] });
    const row = (await screen.findByText("Builder has a question")).closest("li")!;
    expect(row).toHaveAttribute("data-key", "question:q_1");
    expect(row).toHaveTextContent(/Fix the README · (just now|\d+ min ago|\d+ h ago|\d+ [A-Z][a-z]+|[A-Z][a-z]{2})/);
    // P2e Task 5 fix round 1: the DecisionCard's avatar carries the role initial
    expect(row.querySelector(".action-avatar")).toHaveAttribute("data-initial", "B");
    expect(row.textContent).not.toMatch(/\b(r|t|q|wf)_[0-9a-f]+/); // repolish Task 7 (C29)
  });

  it("H snoozes the selected item by key and offers Undo", async () => {
    mockMatchMedia(true);
    const { calls } = renderApp(<App />, {
      route: "/",
      inboxItems: [question, delivery],
      routes: {
        [`POST /api/inbox/items/${enc("question:q_1")}/snooze`]: (body) => json({ key: "question:q_1", until: (body as { until: string }).until }),
        [`POST /api/inbox/items/${enc("question:q_1")}/restore`]: () => json({ key: "question:q_1" }),
      },
    });
    await screen.findByText("Builder has a question");
    const before = Date.now();
    await userEvent.keyboard("jh");
    await waitFor(() => expect(posts(calls)).toEqual([`/api/inbox/items/${enc("question:q_1")}/snooze`]));
    const until = Date.parse((calls.find((c) => c.method === "POST")!.body as { until: string }).until);
    expect(until - before).toBeGreaterThanOrEqual(3_600_000 - 1000);
    expect(until - before).toBeLessThan(3_600_000 + 5000);
    expect(await screen.findByText(/^Snoozed until /)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(posts(calls)).toContain(`/api/inbox/items/${enc("question:q_1")}/restore`));
  });

  it("the selection is the key: a row arriving above it never takes H", async () => {
    mockMatchMedia(true);
    let items: InboxItem[] = [delivery];
    const { calls } = renderApp(<App />, {
      route: "/",
      inboxItems: () => items,
      routes: {
        [`POST /api/inbox/items/${enc("delivery:t_1")}/snooze`]: (body) => json({ key: "delivery:t_1", until: (body as { until: string }).until }),
      },
    });
    await screen.findByText("PR ready: Fix docs drift");
    await userEvent.keyboard("j");
    items = [question, delivery];
    act(() => latestSource().emit(event({ id: 41, subject_type: "question", subject_id: "q_1", kind: "question.created", data: {} })));
    await screen.findByText("Builder has a question");
    await userEvent.keyboard("h");
    await waitFor(() => expect(posts(calls)).toEqual([`/api/inbox/items/${enc("delivery:t_1")}/snooze`]));
  });

  it("after a clear nothing is selected: E twice clears one item", async () => {
    mockMatchMedia(true);
    const other = item({ ...delivery, key: "finished:r_2", kind: "finished", title: "Builder finished its turn", href: "/runs/r_2" });
    let items: InboxItem[] = [delivery, other];
    const { calls } = renderApp(<App />, {
      route: "/",
      inboxItems: () => items,
      routes: {
        [`POST /api/inbox/items/${enc("delivery:t_1")}/clear`]: () => { items = [other]; return json({ key: "delivery:t_1" }); },
        [`POST /api/inbox/items/${enc("finished:r_2")}/clear`]: () => json({ key: "finished:r_2" }),
      },
    });
    await screen.findByText("PR ready: Fix docs drift");
    await userEvent.keyboard("je");
    await waitFor(() => expect(screen.queryByText("PR ready: Fix docs drift")).toBeNull());
    await userEvent.keyboard("e");
    expect(posts(calls)).toEqual([`/api/inbox/items/${enc("delivery:t_1")}/clear`]);
  });

  it("E on a question does nothing and says why inline", async () => {
    mockMatchMedia(true);
    const { calls } = renderApp(<App />, { route: "/", inboxItems: [question] });
    await screen.findByText("Builder has a question");
    const row = screen.getByText("Builder has a question").closest("li")!;
    // fix round 1: the live region is there, empty, before it speaks (a
    // region inserted already filled is not announced by some readers)
    const status = within(row).getByRole("status");
    expect(status).toBeEmptyDOMElement();
    await userEvent.keyboard("je");
    expect(within(row).getByRole("status")).toBe(status);
    expect(status).toHaveTextContent("Answer it first.");
    expect(posts(calls)).toEqual([]);
  });

  // fix round 1: a menu opened by a swipe or a tap closes like any popup
  // P2e Task 5 fix round 1: the needs-you card has its snoozes as buttons (no menu)
  it("a needs-you card offers the primary, Snooze 1 hour and the later snoozes; no Clear", async () => {
    const { router } = renderApp(<App />, { route: "/", inboxItems: [question] });
    const row = (await screen.findByText("Builder has a question")).closest("li")!;
    expect(within(row).getAllByRole("button").map((b) => b.textContent)).toEqual([
      "Answer", "Snooze 1 hour", "Snooze until this evening", "Snooze until tomorrow",
    ]);
    await userEvent.click(within(row).getByRole("button", { name: "Answer" }));
    await waitFor(() => expect(router.location.pathname).toBe("/questions/q_1"));
  });

  it("E clears a delivery with Undo; U still undoes after the toast is gone", async () => {
    mockMatchMedia(true);
    let items: InboxItem[] = [delivery];
    const { calls } = renderApp(<App />, {
      route: "/",
      inboxItems: () => items,
      routes: {
        [`POST /api/inbox/items/${enc("delivery:t_1")}/clear`]: () => { items = []; return json({ key: "delivery:t_1" }); },
        [`POST /api/inbox/items/${enc("delivery:t_1")}/restore`]: () => { items = [delivery]; return json({ key: "delivery:t_1" }); },
      },
    });
    await screen.findByText("PR ready: Fix docs drift");
    await userEvent.keyboard("je");
    expect(await screen.findByText("Cleared")).toBeInTheDocument();
    expect(await screen.findByText("Nothing needs you.")).toBeInTheDocument();
    act(() => void toast.dismiss()); // the toast timed out
    await waitFor(() => expect(screen.queryByRole("button", { name: "Undo" })).toBeNull());
    await userEvent.keyboard("u");
    await waitFor(() => expect(posts(calls)).toContain(`/api/inbox/items/${enc("delivery:t_1")}/restore`));
    expect(await screen.findByText("PR ready: Fix docs drift")).toBeInTheDocument();
  });

  it("a 404 on snooze removes the row silently", async () => {
    mockMatchMedia(true);
    let items: InboxItem[] = [question];
    renderApp(<App />, {
      route: "/",
      inboxItems: () => items,
      routes: {
        [`POST /api/inbox/items/${enc("question:q_1")}/snooze`]: () => { items = []; return json({ detail: "not found" }, 404); },
      },
    });
    await screen.findByText("Builder has a question");
    await userEvent.keyboard("jh");
    expect(await screen.findByText("Nothing needs you.")).toBeInTheDocument();
    expect(screen.queryByText(/^Snoozed/)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("another error shows inline in its row, never as a toast", async () => {
    mockMatchMedia(true);
    renderApp(<App />, {
      route: "/",
      inboxItems: [delivery],
      routes: { [`POST /api/inbox/items/${enc("delivery:t_1")}/clear`]: () => json({ detail: "database is locked" }, 500) },
    });
    await screen.findByText("PR ready: Fix docs drift");
    await userEvent.keyboard("je");
    const row = screen.getByText("PR ready: Fix docs drift").closest("li")!;
    expect(await within(row).findByRole("alert")).toHaveTextContent("database is locked");
    expect(screen.queryByText("Cleared")).toBeNull();
  });

  it("a Ready row's ⋯ menu has three snoozes and Clear when allowed", async () => {
    const { calls } = renderApp(<App />, {
      route: "/",
      inboxItems: [question, delivery],
      routes: { [`POST /api/inbox/items/${enc("delivery:t_1")}/snooze`]: (body) => json({ key: "delivery:t_1", until: (body as { until: string }).until }) },
    });
    await screen.findByText("Builder has a question");
    const dRow = screen.getByText("PR ready: Fix docs drift").closest("li")!;
    await userEvent.click(within(dRow).getByText("More actions"));
    expect(within(dRow).getByRole("button", { name: "Clear" })).toBeInTheDocument();
    await userEvent.click(within(dRow).getByRole("button", { name: "Snooze until tomorrow" }));
    await waitFor(() => expect(posts(calls)).toEqual([`/api/inbox/items/${enc("delivery:t_1")}/snooze`]));
    const until = new Date((calls.find((c) => c.method === "POST")!.body as { until: string }).until);
    expect([until.getHours(), until.getMinutes()]).toEqual([8, 0]);
  });

  it("snooze times: this evening is 20:00 local, tomorrow 20:00 once past; tomorrow is 08:00", () => {
    const morning = new Date(2026, 9, 8, 9, 30);
    const c1 = snoozeChoices(morning);
    expect(c1.hour.getTime() - morning.getTime()).toBe(3_600_000);
    expect(c1.evening).toEqual(new Date(2026, 9, 8, 20, 0));
    expect(c1.tomorrow).toEqual(new Date(2026, 9, 9, 8, 0));
    const late = new Date(2026, 9, 8, 21, 0);
    expect(snoozeChoices(late).evening).toEqual(new Date(2026, 9, 9, 20, 0));
  });

  it("swipe right opens; swipe left shows the snooze choices", async () => {
    const { router } = renderApp(<App />, { route: "/", inboxItems: [question, delivery] });
    const dRow = (await screen.findByText("PR ready: Fix docs drift")).closest("li")!;
    const swipe = (node: Element, from: number, to: number) => act(() => {
      node.dispatchEvent(new PointerEvent("pointerdown", { clientX: from, clientY: 10, bubbles: true, pointerId: 1 }));
      node.dispatchEvent(new PointerEvent("pointermove", { clientX: to, clientY: 10, bubbles: true, pointerId: 1 }));
      node.dispatchEvent(new PointerEvent("pointerup", { clientX: to, clientY: 10, bubbles: true, pointerId: 1 }));
    });
    swipe(dRow, 250, 100);
    expect(dRow.querySelector("details")).toHaveAttribute("open");
    expect(within(dRow).getByRole("button", { name: "Snooze 1 hour" })).toBeVisible();
    swipe(dRow, 100, 250);
    await waitFor(() => expect(router.location.pathname).toBe("/tasks/t_1"));
  });

  it("phone: no single-key shortcuts", async () => {
    mockMatchMedia(false);
    const { calls } = renderApp(<App />, { route: "/", inboxItems: [delivery] });
    await screen.findByText("PR ready: Fix docs drift");
    await userEvent.keyboard("jeh");
    expect(posts(calls)).toEqual([]);
  });

  it("Enter opens the selected item", async () => {
    mockMatchMedia(true);
    const { router } = renderApp(<App />, { route: "/", inboxItems: [question, delivery] });
    await screen.findByText("Builder has a question");
    await userEvent.keyboard("jj{Enter}");
    await waitFor(() => expect(router.location.pathname).toBe("/tasks/t_1"));
  });

  // P2e Task 5: the zero state counts moving tasks (Home's counts), not runs.
  it("zero state", async () => {
    renderApp(<App />, { route: "/", inboxItems: [], home: { counts: { needs_you: 0, moving: 1, ready: 0, snoozed: 0, done: 0 } } });
    expect(await screen.findByText("Nothing needs you.")).toBeInTheDocument();
    expect(screen.getByText("1 task is moving.")).toBeInTheDocument();
  });

  it("zero state counts the tasks that are moving", async () => {
    renderApp(<App />, { route: "/", inboxItems: [], home: { counts: { needs_you: 0, moving: 2, ready: 0, snoozed: 0, done: 0 } } });
    expect(await screen.findByText("2 tasks are moving.")).toBeInTheDocument();
  });

  it("the Cleared filter lists the cleared items with Restore", async () => {
    const { calls } = renderApp(<App />, {
      route: "/",
      inboxItems: [question],
      routes: {
        "GET /api/inbox/items": (_body, url) =>
          url.searchParams.get("cleared") === "true"
            ? json({ items: [delivery], needs_you: 0 })
            : json({ items: [question], needs_you: 1 }),
        [`POST /api/inbox/items/${enc("delivery:t_1")}/restore`]: () => json({ key: "delivery:t_1" }),
      },
    });
    await screen.findByText("Builder has a question");
    const toggle = screen.getByRole("button", { name: "Cleared items" });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    const cleared = await screen.findByRole("region", { name: "Cleared in the last 7 days" });
    expect(within(cleared).getByRole("link", { name: "PR ready: Fix docs drift" })).toHaveAttribute("href", "/tasks/t_1");
    await userEvent.click(within(cleared).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(posts(calls)).toEqual([`/api/inbox/items/${enc("delivery:t_1")}/restore`]));
  });

  it("ringOfKind", () => {
    expect(["approval", "question", "stuck", "delivery", "stack_review", "finished", "paused", "other"].map(ringOfKind)).toEqual([
      "needs_you", "needs_you", "stuck", "ready", "ready", "ready", "quiet", "waiting",
    ]);
  });

  // Ported from InboxGroups.test.tsx: every old group stays reachable.
  it("ported: questions, failures, finished runs, deliveries and stack reviews each link to their page", async () => {
    const { router } = renderApp(<App />, { route: "/", inboxItems: [
      item({ key: "approval:q_p", kind: "approval", title: "Builder wants to run a command", detail: "Needs a push", href: "/questions/q_p" }),
      item({ key: "stuck:q_f", kind: "stuck", title: "Builder stopped after an error", detail: "Broke the build", href: "/questions/q_f" }),
      item({ key: "stuck:r_x", kind: "stuck", title: "Reviewer stopped after an error", detail: "Crashed quietly", href: "/runs/r_x", primary: null }),
      item({ key: "delivery:t_3", kind: "delivery", section: "ready", title: "PR ready: Add logging", detail: "PR #7 · draft, not approved", href: "/tasks/t_3", primary: "Review" }),
      item({ key: "stack_review:sr_1", kind: "stack_review", section: "ready", title: "Stack review finished", detail: "octo/app #12, #13", href: "/stack-reviews/sr_1", primary: "Review" }),
      item({ key: "finished:r_i", kind: "finished", section: "ready", title: "Builder finished its turn", detail: "Finished docs", href: "/runs/r_i", primary: "Review" }),
    ] });
    const needs = await screen.findByRole("region", { name: "Needs you" });
    // P2e Task 5 fix round 1: needs-you items are DecisionCards; each opens its page
    const opens = async (title: string, label: string, href: string) => {
      const region = await screen.findByRole("region", { name: "Needs you" });
      const card = (await within(region).findByRole("heading", { name: title })).closest("li")!;
      await userEvent.click(within(card).getByRole("button", { name: label }));
      await waitFor(() => expect(router.location.pathname).toBe(href));
      await userEvent.click(screen.getByRole("link", { name: /^Home/ }));
    };
    expect(needs).toHaveTextContent("Needs a push");
    await opens("Builder wants to run a command", "Answer", "/questions/q_p");
    await opens("Builder stopped after an error", "Answer", "/questions/q_f");
    await opens("Reviewer stopped after an error", "Open", "/runs/r_x");
    await screen.findByRole("region", { name: "Ready" });
    const ready = screen.getByRole("region", { name: "Ready" });
    expect(within(ready).getByRole("link", { name: "PR ready: Add logging" })).toHaveAttribute("href", "/tasks/t_3");
    // fix round 1: the PR's state is back on the row (the server's detail)
    expect(within(ready).getByRole("link", { name: "PR ready: Add logging" }).closest("li")).toHaveTextContent("PR #7 · draft, not approved");
    expect(within(ready).getByRole("link", { name: "Stack review finished" })).toHaveAttribute("href", "/stack-reviews/sr_1");
    expect(ready).toHaveTextContent("octo/app #12, #13");
    expect(within(ready).getByRole("link", { name: "Builder finished its turn" })).toHaveAttribute("href", "/runs/r_i");
  });

  it("ported: the inbox never answers: a and d send nothing", async () => {
    mockMatchMedia(true);
    const { calls } = renderApp(<App />, { route: "/", inboxItems: [question] });
    await screen.findByText("Builder has a question");
    await userEvent.keyboard("adjad");
    expect(posts(calls)).toEqual([]);
  });

  it("ported: a question arriving live shows up in Needs you", async () => {
    let items: InboxItem[] = [];
    renderApp(<App />, { route: "/", inboxItems: () => items });
    await screen.findByText("Nothing needs you.");
    items = [question];
    act(() => latestSource().emit(event({ id: 40, subject_type: "question", subject_id: "q_1", kind: "question.created", data: {} })));
    const needs = await screen.findByRole("region", { name: "Needs you" });
    expect(await within(needs).findByRole("heading", { name: "Builder has a question" })).toBeInTheDocument();
  });

  it("ported: a snooze from another tab refreshes the list live", async () => {
    let items: InboxItem[] = [question];
    renderApp(<App />, { route: "/", inboxItems: () => items });
    await screen.findByText("Builder has a question");
    items = [];
    act(() => latestSource().emit(event({ id: 42, subject_type: "inbox", subject_id: "question:q_1", kind: "inbox.snoozed", data: {} })));
    expect(await screen.findByText("Nothing needs you.")).toBeInTheDocument();
  });

  it("ported: Linear issues waiting on the operator stay under Needs you", async () => {
    renderApp(<App />, {
      route: "/",
      inboxItems: [],
      routes: { "GET /api/linear/issues": () => json([linearIssue()]) },
    });
    const needs = await screen.findByRole("region", { name: "Needs you" });
    expect(await within(needs).findByRole("region", { name: "From Linear" })).toBeInTheDocument();
    expect(screen.queryByText("Nothing needs you.")).toBeNull();
  });
});

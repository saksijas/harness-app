/*
 * The Inbox on Home (repolish Task 15, spec §12.3, R5, R6, R17), since Pair
 * Task 17 a board of task cards. What stays of the Inbox on Home: the items
 * of no task (they have no card), the Cleared items with Restore, and the
 * snooze choices. Each task's own item is its card's primary action and `⋯`
 * (TaskCard.test.tsx, Home.test.tsx).
 *
 * Failure modes, written before the page:
 * 1. an item of no task (a stack review, a question no task owns) is lost;
 * 2. Clear is offered on an item the operator still owes;
 * 3. a cleared item cannot be restored;
 * 4. a phone acts on single keys.
 *
 * Pair Task 17 removed the cases of the old Needs you / Ready lists (the
 * board has no such lists): see task-17-report.md for each by name.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { toast } from "sonner";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { inboxItem as item } from "../test/fixtures";
import { json, mockMatchMedia, renderApp } from "../test/utils";
import { ringOfKind, snoozeChoices } from "../components/InboxList";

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
const orphan = item({ key: "question:q_9", question_id: "q_9", href: "/questions/q_9", run_id: null, task_id: null, title: "The orchestrator asks" });
const review = item({
  key: "stack_review:sr_1", kind: "stack_review", section: "ready", title: "Stack review finished",
  detail: "octo/app #11", role: "stack_review", href: "/stack-reviews/sr_1", primary: "Review",
  run_id: null, question_id: null, task_id: null,
});

describe("Inbox on Home (Pair Task 17)", () => {
  it("items of no task are listed under Needs you; a task's item is its card", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/", inboxItems: [question, orphan, review] });
    const needs = await screen.findByRole("region", { name: "Needs you" });
    const loose = await within(needs).findByRole("region", { name: "Not on a task" });
    expect(within(loose).getByText("The orchestrator asks")).toBeInTheDocument();
    expect(within(loose).getByRole("link", { name: "Stack review finished" })).toHaveAttribute("href", "/stack-reviews/sr_1");
    expect(within(loose).queryByText("Builder has a question")).toBeNull(); // t_1's card holds it
    await waitFor(() => expect(within(needs).getByRole("heading", { name: /^Needs you/ })).toHaveTextContent("Needs you · 1"));
  });

  it("a needs-you item of no task offers its primary and the snoozes; no Clear", async () => {
    mockMatchMedia(true);
    const { router } = renderApp(<App />, { route: "/", inboxItems: [orphan] });
    const row = (await screen.findByText("The orchestrator asks")).closest("li")!;
    expect(within(row).getAllByRole("button").map((b) => b.textContent)).toEqual([
      "Answer", "Snooze 1 hour", "Snooze until this evening", "Snooze until tomorrow",
    ]);
    await userEvent.click(within(row).getByRole("button", { name: "Answer" }));
    await waitFor(() => expect(router.location.pathname).toBe("/questions/q_9"));
  });

  it("phone: no single-key shortcuts", async () => {
    mockMatchMedia(false);
    const { calls } = renderApp(<App />, { route: "/", inboxItems: [review], routes: {
      [`POST /api/inbox/items/${enc("stack_review:sr_1")}/clear`]: () => json({ ok: true }),
    } });
    await screen.findByText("Stack review finished");
    await userEvent.keyboard("jeh{Enter}");
    expect(posts(calls)).toEqual([]);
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
    const toggle = await screen.findByRole("button", { name: "Cleared items" });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    const cleared = await screen.findByRole("region", { name: "Cleared in the last 7 days" });
    expect(within(cleared).getByRole("link", { name: "PR ready: Fix docs drift" })).toHaveAttribute("href", "/tasks/t_1");
    await userEvent.click(within(cleared).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(posts(calls)).toEqual([`/api/inbox/items/${enc("delivery:t_1")}/restore`]));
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

  it("ringOfKind", () => {
    expect(["approval", "question", "stuck", "delivery", "stack_review", "finished", "paused", "other"].map(ringOfKind)).toEqual([
      "needs_you", "needs_you", "stuck", "ready", "ready", "ready", "quiet", "waiting",
    ]);
  });
});

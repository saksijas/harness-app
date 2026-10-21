// CLI Chat Task 3: Chat edge to edge with one top bar, a CLI footer and a
// Crew drawer (docs/superpowers/plans/2026-10-20-cli-chat-delivery-2.md;
// spec §3.2, §3.4, §3.5).
//
// Failure modes, written first:
// 1. the crew panel or row still renders (the drawer must replace both);
// 2. the footer's crew button, its counts or `c` do not open the drawer;
// 3. `c` typed into the composer opens the drawer instead of typing;
// 4. "need you" does not jump to the oldest open decision (the pill's job),
//    or is clickable with nothing waiting;
// 5. the search toggle is lost with the header;
// 6. `a` answers the docked decision while the drawer is open;
// 7. a footer field shows noise: % left from a stale or missing reading, PRs
//    that are not watched any more, a link to the oldest PR, "last reply"
//    with no reply; or a crew count hidden at 0;
// 8. `c` missing from the keyboard map;
// 9. the safe-area inset stays on the composer instead of the footer (the
//    last thing on screen): checked in tokens.test.ts, a CSS-text check,
//    since Chromium cannot fake the inset.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { Chat } from "./Chat"; // CLI Chat Task 4
import { approvalCard } from "../components/ApprovalCard.test";
import { listHotkeys } from "../lib/hotkeys";
import { activeRun, message, overview, task } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";

const scrollIntoView = vi.fn();
beforeEach(() => {
  Element.prototype.scrollIntoView = scrollIntoView as unknown as Element["scrollIntoView"];
  scrollIntoView.mockClear();
  // vaul (the drawer) captures the pointer on a press; jsdom has no capture
  Element.prototype.setPointerCapture ??= () => {};
  Element.prototype.releasePointerCapture ??= () => {};
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

type Over = Record<string, () => Response>;

function routes(over: Over = {}) {
  return mockApi({
    "GET /api/overview": () =>
      json(
        overview({
          runs: [activeRun({ id: "r_1", short_title: "Calm one", title: "Calm one", status: "running" })],
          queue: [task({ id: "t_q", title: "Later task", short_title: "Later task" })],
        }),
      ),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/conversation": () =>
      json({
        messages: [message({ direction: "orch_to_user", text: "Hi", created_at: ago(5) })],
        orchestrator_on: true,
        next_before: null,
      }),
    "GET /api/approvals": () =>
      json({ cards: [approvalCard({ question_id: "q_1", offer: null, group: "a" })], groups: [], notices: [] }),
    ...over,
  });
}

async function footer() {
  return screen.findByRole("group", { name: "Status" });
}

describe.each([
  ["desktop", true],
  ["phone", false],
] as const)("CLI Chat layout on %s", (_name, desktop) => {
  it("no crew panel or row; the footer's crew button and counts open the drawer", async () => {
    mockMatchMedia(desktop);
    routes();
    const user = userEvent.setup();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const foot = await footer();
    await screen.findByText("Hi");
    expect(screen.queryByRole("complementary", { name: "Crew" })).toBeNull();
    expect(screen.queryByRole("navigation", { name: "Crew" })).toBeNull();
    for (const name of ["crew ▸", "1 working", "1 queued"]) {
      await user.click(await within(foot).findByRole("button", { name }));
      const dialog = await screen.findByRole("dialog", { name: "Crew" });
      expect(dialog).toHaveClass(desktop ? "sheet-right" : "sheet-bottom");
      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByRole("dialog", { name: "Crew" })).toBeNull());
    }
  });
  it("one top bar: the tabs and the search; the heading stays for screen readers; no pill", async () => {
    mockMatchMedia(desktop);
    routes();
    const { container } = renderPage(<App />, { path: "/chat", route: "/*" });
    await footer();
    const bar = container.querySelector(".chat-topbar")!;
    expect(bar).not.toBeNull();
    expect(within(bar as HTMLElement).getByRole("tablist", { name: "Chat views" })).toBeInTheDocument();
    expect(within(bar as HTMLElement).getByRole("button", { name: "Search chat" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Orchestrator" })).toHaveClass("sr-only");
    expect(container.querySelector(".chat-head, .need-pill, .need-wrap")).toBeNull();
  });
});

describe("CLI Chat keys and jumps", () => {
  it("c opens the crew, but typed into the composer it is a letter", async () => {
    mockMatchMedia(true);
    routes();
    const user = userEvent.setup();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const box = await screen.findByRole("textbox", { name: "Message to the orchestrator" });
    await user.click(box);
    await user.keyboard("c");
    expect(box).toHaveValue("c");
    expect(screen.queryByRole("dialog", { name: "Crew" })).toBeNull();
    await user.clear(box);
    box.blur();
    await user.keyboard("c");
    expect(await screen.findByRole("dialog", { name: "Crew" })).toBeVisible();
  });
  it("the keyboard map lists c in the chat scope", async () => {
    mockMatchMedia(true);
    routes();
    renderPage(<App />, { path: "/chat", route: "/*" });
    await footer();
    await waitFor(() =>
      expect(listHotkeys()).toContainEqual({ keys: "c", label: "Open the crew", scope: "chat" }),
    );
  });
  it("need you jumps to the oldest of two open decisions", async () => {
    mockMatchMedia(true);
    routes({
      "GET /api/approvals": () =>
        json({
          cards: [
            approvalCard({ question_id: "q_new", task_title: "Newer", created_at: ago(10), offer: null, group: "a" }),
            approvalCard({ question_id: "q_old", task_title: "Older", created_at: ago(60), offer: null, group: "b" }),
          ],
          groups: [],
          notices: [],
        }),
    });
    const user = userEvent.setup();
    renderPage(<App />, { path: "/chat", route: "/*" });
    const need = await within(await footer()).findByRole("button", { name: "2 questions need you" });
    await waitFor(() => expect(document.querySelector('li[data-key="c:q_old"]')).not.toBeNull());
    scrollIntoView.mockClear();
    await user.click(need);
    const waiting = document.querySelectorAll('[data-waiting="true"]');
    expect(waiting[0]).toBe(document.querySelector('li[data-key="c:q_old"]'));
    expect(scrollIntoView.mock.contexts.at(-1)).toBe(waiting[0]);
  });
  it("need you is disabled with nothing waiting", async () => {
    mockMatchMedia(true);
    routes({ "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }) });
    renderPage(<App />, { path: "/chat", route: "/*" });
    expect(await within(await footer()).findByRole("button", { name: "0 questions need you" })).toBeDisabled();
  });
  it("the search toggle lives in the top bar", async () => {
    mockMatchMedia(true);
    routes();
    const user = userEvent.setup();
    renderPage(<App />, { path: "/chat", route: "/*" });
    await user.click(await screen.findByRole("button", { name: "Search chat" }));
    expect(await screen.findByRole("searchbox", { name: "Search messages" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Search chat" })).toHaveAttribute("aria-expanded", "true");
  });
  it("a does not answer the docked decision while the drawer is open", async () => {
    mockMatchMedia(true);
    const calls = routes({ "POST /api/questions/q_1/answer": () => json({}) });
    const user = userEvent.setup();
    renderPage(<App />, { path: "/chat", route: "/*" });
    await within(await footer()).findByRole("button", { name: "1 question needs you" });
    await waitFor(() => expect(document.querySelector('li[data-key="c:q_1"]')).not.toBeNull());
    await user.keyboard("c");
    await screen.findByRole("dialog", { name: "Crew" });
    await user.keyboard("a");
    await user.keyboard("d");
    expect(calls.filter((c) => c.method === "POST")).toEqual([]);
    // closed, the same key answers again (the guard is the open dialog, not a lost key)
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Crew" })).toBeNull());
    (document.activeElement as HTMLElement | null)?.blur();
    await user.keyboard("a");
    await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
  });
});

const WIN = (used: number, age = 0) => ({ kind: "session", used_percent: used, resets_at: null, age_s: age });
const ACCOUNT = { cooldown_until: null, runtime: "claude", state: "ready", usage_age_s: 0 };
const capacityOf = (capacity: unknown[]) =>
  json({ accounts: [], active_runs: 0, capacity, max_concurrent_runs: 2 });
const watch = (id: string, number: number, state: string) => ({
  id,
  number,
  state,
  url: `https://github.com/o/app/pull/${number}`,
  slug: "o/app",
  checks: "",
  checks_failing: 0,
  checks_passed: 0,
  checks_total: 0,
  judge_error: null,
  last_error: null,
  next_poll_at: ago(-5),
  open_comments: 0,
  pr_state: "OPEN",
  stop_reason: null,
  task_id: null,
});

describe("CLI Chat footer fields", () => {
  it("shows orchestrator on, the tightest fresh account, live PR watches and the last reply", async () => {
    mockMatchMedia(true);
    routes({
      "GET /api/accounts": () =>
        capacityOf([
          { ...ACCOUNT, alias: "claude-a", windows: [WIN(58), WIN(30)] }, // 42% left at the tightest
          { ...ACCOUNT, alias: "claude-b", windows: [WIN(95, 7 * 3600)] }, // stale: skipped
          { ...ACCOUNT, alias: "codex-a", usage_age_s: null, windows: [] }, // no reading
        ]),
      "GET /api/pr-watches": () =>
        json([watch("w_1", 11, "watching"), watch("w_2", 12, "parked"), watch("w_3", 13, "watching")]),
    });
    renderPage(<App />, { path: "/chat", route: "/*" });
    const foot = await footer();
    await within(foot).findByText(/42% left/);
    expect(foot).toHaveTextContent("orchestrator on");
    const prs = await within(foot).findByRole("link", { name: "2 PRs watched" });
    expect(prs).toHaveAttribute("href", "https://github.com/o/app/pull/13");
    expect(foot).toHaveTextContent(/last reply 5 min ago/);
  });
  it("leaves out fields with no data, but keeps the three crew counts at 0", async () => {
    mockMatchMedia(true);
    routes({
      "GET /api/overview": () => json(overview({ runs: [], queue: [] })),
      "GET /api/conversation": () =>
        json({ messages: [message({ direction: "user_to_orch", text: "hello" })], orchestrator_on: false, next_before: null }),
      "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }),
      "GET /api/accounts": () => capacityOf([{ ...ACCOUNT, alias: "claude-a", windows: [WIN(10, 7 * 3600)] }]),
      "GET /api/pr-watches": () => json([watch("w_1", 11, "parked")]),
    });
    renderPage(<App />, { path: "/chat", route: "/*" });
    const foot = await footer();
    await within(foot).findByRole("button", { name: "0 working" });
    expect(within(foot).getByRole("button", { name: "0 questions need you" })).toBeInTheDocument();
    expect(within(foot).getByRole("button", { name: "0 queued" })).toBeInTheDocument();
    expect(foot).toHaveTextContent("orchestrator off");
    await waitFor(() => expect(foot.textContent).not.toMatch(/% left|PRs? watched|last reply/));
  });
  it("only https PR links become links", async () => {
    mockMatchMedia(true);
    routes({ "GET /api/pr-watches": () => json([{ ...watch("w_1", 11, "watching"), url: "javascript:alert(1)" }]) });
    renderPage(<App />, { path: "/chat", route: "/*" });
    const foot = await footer();
    await within(foot).findByText("1 PR watched");
    expect(within(foot).queryByRole("link")).toBeNull();
  });
});

// CLI Chat Task 4: look-B rows keep what the bubbles did: a failed send keeps
// its marker, reason, Retry and Discard; an older long reply still folds.
describe("CLI Chat Task 4: rows", () => {
  it("a failed send row keeps its › marker and Retry and Discard", async () => {
    routes({ "POST /api/chat": () => json({ detail: "the orchestrator is busy" }, 503) });
    renderPage(<Chat />);
    await userEvent.type(await screen.findByLabelText("Message to the orchestrator"), "keep this{Enter}");
    expect(await screen.findByRole("alert")).toHaveTextContent("Not sent");
    const row = screen.getByText("keep this").closest("li")!;
    expect(row).toHaveClass("msg", "mine", "failed");
    expect(row.querySelector(".msg-mark")).toHaveTextContent("›");
    expect(within(row).getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "Discard" })).toBeInTheDocument();
  });

  it("an older long reply still folds behind Show more", async () => {
    const long = Array.from({ length: 30 }, (_, i) => `row ${i}`).join("\n");
    routes({
      "GET /api/conversation": () =>
        json({
          messages: [
            message({ id: "m_1", direction: "orch_to_user", text: `old\n${long}`, created_at: ago(2) }),
            message({ id: "m_2", direction: "orch_to_user", text: "newest", created_at: ago(1) }),
          ],
          orchestrator_on: true,
          next_before: null,
        }),
    });
    renderPage(<Chat />);
    await screen.findByText("newest");
    const more = screen.getByRole("button", { name: "Show more" });
    const row = more.closest("li")!;
    expect(row.querySelector(".msg-mark")).toHaveTextContent("●");
    expect(row.querySelector(".msg-text")).toHaveClass("folded");
  });
});
// end CLI Chat Task 4

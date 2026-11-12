import { mkdirSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";
import { needChromium } from "./look";

// 083 T6: the Run page's transcript in a real browser (real layout, real
// scrolling, a real IntersectionObserver; jsdom has none of them). No daemon:
// `vite preview` serves the build, the spec answers /api and drives the live
// stream through a stand-in EventSource. Ways it can fail, written first:
// 1. a new line drags the reader down while they read further up;
// 2. a reader at the end of the feed is left behind (no auto-scroll);
// 3. no "Jump to latest" pill, or it does not reach the newest line, or it stays;
// 4. the live line does not show the newest tool call;
// 5. the page scrolls sideways on a phone.
// RUN_SHOTS=<dir> also writes the page in both themes there (report screenshots).

needChromium();

const AT = "2026-11-12T10:00:00Z";
const say = (id: number, text: string) => ({
  id, at: AT, subject_type: "run", subject_id: "r_1", kind: "run.message", data: { text },
  step: { kind: "narration", icon: "say", text, group: null, resets_at: null },
});
const call = (id: number, tool: string, summary: string, text: string, group: string) => ({
  id, at: AT, subject_type: "run", subject_id: "r_1", kind: "run.tool", data: { tool, summary, tool_id: `t${id}` },
  step: { kind: "tool", icon: group, text, group, resets_at: null },
});
const history = [
  ...Array.from({ length: 40 }, (_, i) => say(i + 1, `Line ${i + 1} of the work so far`)),
  call(41, "Read", "/repo/src/core/lock.py", "Read lock.py", "read"),
  call(42, "Read", "/repo/src/core/queue.py", "Read queue.py", "read"),
  call(43, "Edit", "/repo/src/core/lock.py", "Edited lock.py", "edit"),
  call(44, "Bash", "cargo test --workspace", "Ran the tests", "run"),
];
const stage = {
  kind: "delivery", current: "build", round: 1, round_cap: 3, reason: "building",
  states: { plan: "done", build: "current", check: "waiting", review: "waiting", pr: "waiting" },
};
const run = {
  id: "r_1", task_id: "t_1", runtime: "claude", role: "build", account: "claude-a", worktree: "/wt", branch: "sb/t_1",
  session_id: "s", status: "running", last_activity_at: new Date().toISOString(), created_at: new Date().toISOString(), events: [],
};
const task = {
  id: "t_1", title: "Make the queue lock fair", short_title: "Make the queue lock fair", body: "", repo: "app", linear_id: null,
  parent_id: null, status: "active", queue_pos: null, phase: "build", default_runtime: "claude", worktree: null, branch: "sb/t_1",
  created_at: AT, mode: "code", persona_id: null, workflow: "composed", stage,
  next_action: { kind: "open_run", label: "Open run", href: "/runs/r_1" }, step: null, cycle: null, age_seconds: 0, unread: false,
  runs: [run], events: [],
};

async function answerApi(page: Page) {
  await page.addInitScript(() => {
    // the live stream: opens at once; the spec pushes events with window.__emit
    class Source {
      static CONNECTING = 0;
      static OPEN = 1;
      static CLOSED = 2;
      readyState = 1;
      onopen: (() => void) | null = null;
      onmessage: ((m: MessageEvent) => void) | null = null;
      onerror: (() => void) | null = null;
      constructor() {
        (window as unknown as { __emit: (e: unknown) => void }).__emit = (e) =>
          this.onmessage?.(new MessageEvent("message", { data: JSON.stringify(e) }));
        setTimeout(() => this.onopen?.(), 0);
      }
      addEventListener() {}
      close() {}
    }
    (window as unknown as { EventSource: unknown }).EventSource = Source;
  });
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    const body =
      path === "/api/runs/r_1" ? run
      : path === "/api/tasks/t_1" ? task
      : path === "/api/runs/r_1/activity" ? { events: history, next_before: null }
      : path === "/api/runs/r_1/files" ? { base: "abc", total: 0, error: null, files: [] }
      : path === "/api/inbox" ? { questions: [], runs: [] }
      : path === "/api/overview" ? { queue: [], drafts: [], runs: [], pending_questions: 0, last_event_id: 1, needs_you: 0 }
      : {};
    return route.fulfill({ json: body });
  });
}

const emit = (page: Page, e: unknown) => page.evaluate((ev) => (window as unknown as { __emit: (e: unknown) => void }).__emit(ev), e);
const feedEnd = (page: Page) => page.locator(".tl-end");

test("new lines follow a reader at the end, and wait for one who scrolled away", async ({ page }, info) => {
  await answerApi(page);
  await page.goto("/app/runs/r_1");
  const feed = page.getByRole("list", { name: "Activity" });
  await expect(feed.getByText("Line 40 of the work so far")).toBeVisible();
  // 4. the live line names the newest tool call
  await expect(page.locator(".live-line")).toContainText("cargo test --workspace");
  // the tool calls are mono rows; the two reads fold into one
  await expect(feed.getByRole("button", { name: /Read 2 files/ })).toBeVisible();
  expect(await page.locator(".tl-call-head").first().evaluate((el) => getComputedStyle(el).fontFamily)).toMatch(/mono/i);

  // 2. at the end of the feed: a new line comes into view by itself
  await feedEnd(page).scrollIntoViewIfNeeded();
  await page.waitForTimeout(100); // the observer reports
  // twenty lines: far more than the end's margin, so only a real scroll keeps the last in view
  for (let i = 0; i < 20; i++) await emit(page, say(100 + i, i === 19 ? "Follow me" : `More work ${i}`));
  await expect(feed.getByText("Follow me")).toBeInViewport();
  await expect(page.getByRole("button", { name: /Jump to latest/ })).toHaveCount(0);

  // 1. scrolled to the top: nothing moves, the pill shows instead
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.waitForTimeout(100);
  const before = await page.evaluate(() => window.scrollY);
  await emit(page, say(200, "Wait for me"));
  const pill = page.getByRole("button", { name: /Jump to latest/ });
  await expect(pill).toBeVisible();
  await expect(pill).toBeInViewport();
  expect(await page.evaluate(() => window.scrollY)).toBe(before);
  await expect(feed.getByText("Wait for me")).not.toBeInViewport();

  // 3. the pill takes the reader to the newest line and goes
  await pill.click();
  await expect(feed.getByText("Wait for me")).toBeInViewport();
  await expect(pill).toHaveCount(0);

  // 5. no sideways scroll
  expect(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)).toBe(false);

  const dir = process.env.RUN_SHOTS;
  if (dir) {
    mkdirSync(dir, { recursive: true });
    for (const scheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.screenshot({ path: `${dir}/run-${info.project.name}-${scheme}.png`, fullPage: true });
    }
  }
});

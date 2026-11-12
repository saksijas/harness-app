// 083 T8: what the Jo look specs and the baselines show. One fixed day, fixed
// data, no daemon: the same pixels every run. `answer` stubs /api; `openPage`
// freezes the clock and turns animation off.
import type { Page } from "@playwright/test";
import { crewView } from "../src/test/crewFixtures";
import { gateView } from "../src/test/gateFixtures";
import { spendControls } from "../src/test/spendFixtures";
import { board, boardCard, delivery, overview, run, task, taskRow, tasks } from "../src/test/fixtures";

export const NOW = "2026-11-10T12:00:00Z";
const ago = (min: number) => new Date(Date.parse(NOW) - min * 60_000).toISOString();

const cards = [
  boardCard({ task_id: "t_gate", title: "Invoice export", state: "needs_you", dot: "attention", preview: "Plan ready for your review", repo: "app", age_seconds: 900 }),
  boardCard({ task_id: "t_ask", title: "Rate limit the API", state: "needs_you", dot: "attention", preview: "Asks: which limit per minute?", repo: "api", age_seconds: 1800 }),
  boardCard({ task_id: "t_build", title: "Search filters", state: "working", dot: "working", preview: "Running the tests", repo: "app", age_seconds: 420 }),
  boardCard({ task_id: "t_login", title: "Login bug", state: "working", dot: "working", preview: "Editing auth.ts", repo: "app", age_seconds: 180 }),
  boardCard({ task_id: "t_docs", title: "Docs drift", state: "done", dot: "success", preview: "Merged", repo: "docs", age_seconds: 7200 }),
];

const agent = (over: Record<string, unknown>) => ({
  id: "r_1", source: "run", role: "agent · build", label: "Search filters", repo: "app", task_id: "t_build",
  account: "claude-a", state: "running", started_at: ago(30), ended_at: null, last_line: "Running the tests",
  run_id: "r_1", can_steer: true, cost_usd: 0.42, ...over,
});
const agents = [
  agent({}),
  agent({ id: "r_2", label: "Login bug", task_id: "t_login", run_id: "r_2", last_line: "Editing auth.ts", cost_usd: 0.18 }),
  agent({ id: "r_3", label: "Rate limit the API", repo: "api", task_id: "t_ask", run_id: "r_3", state: "waiting", last_line: "Asked a question", account: "claude-b" }),
  agent({ id: "r_4", label: "Invoice export", task_id: "t_gate", run_id: "r_4", state: "failed", ended_at: ago(50), last_line: "Tests failed", cost_usd: 1.1 }),
  agent({ id: "r_5", label: "Docs drift", repo: "docs", task_id: "t_docs", run_id: "r_5", state: "ended", ended_at: ago(240), last_line: "Done", cost_usd: 0.07 }),
];

const taskRows = [
  taskRow({ task: tasks.gate, section: "needs_you" }),
  taskRow({ task: tasks.building, section: "moving" }),
  taskRow({ task: tasks.capacity, section: "snoozed", snoozed_until: "2026-11-11T09:00:00+00:00" }),
  taskRow({ task: tasks.delivered, section: "done" }),
  taskRow({ task: tasks.merged, section: "done" }),
];

const wt = (over: object) => ({
  path: "/w/app/a", repo: "app", branch: "sb/a", task_id: "t_build", task_title: "Search filters", task_status: "active",
  kind: "task", dot: "working", state: "Working", age_seconds: 1800, disk_bytes: 48_000_000, dirty: true, live_run: true, can_clean: false, ...over,
});
const worktrees = {
  rows: [
    wt({}),
    wt({ path: "/w/app/b", branch: "sb/b", task_id: "t_login", task_title: "Login bug", dirty: false, live_run: false, can_clean: true, dot: "neutral", state: "Resting", disk_bytes: 31_000_000 }),
    wt({ path: "/w/docs/c", repo: "docs", branch: "sb/c", task_id: "t_docs", task_title: "Docs drift", kind: "leftover", dirty: null, live_run: false, can_clean: true, dot: "neutral", state: "Closed", disk_bytes: 2_000_000, task_status: "done" }),
  ],
  total_bytes: 81_000_000,
};

const session = (run_id: string, state: string, role = "build") => ({
  run_id, agent_id: null, role, runtime: "claude", state, quiet_minutes: null, age_seconds: 300, last_line: "Running the tests", permission_mode: "asks",
});
const tree = {
  repos: [
    {
      alias: "app", default_branch: "main",
      worktrees: [
        { key: "t_build", kind: "task", path: "/w/app/a", branch: "sb/a", task_id: "t_build", task_title: "Search filters", dirty: true, ahead: 2, behind: 0, sessions: [session("r_1", "running")], earlier: [] },
        { key: "t_login", kind: "task", path: "/w/app/b", branch: "sb/b", task_id: "t_login", task_title: "Login bug", dirty: false, ahead: 1, behind: 0, sessions: [session("r_2", "idle", "review")], earlier: [] },
      ],
    },
  ],
};

const detail = {
  ...task({
    id: "t_build", title: "Search filters", short_title: "Search filters", status: "active", mode: "deliver", workflow: "composed",
    branch: "sb/t_build", stage: tasks.building.stage, next_action: tasks.building.next_action, created_at: ago(120),
  }),
  runs: [run({ id: "r_1", task_id: "t_build", status: "running", created_at: ago(30), last_activity_at: ago(1) })],
  events: [],
  delivery: delivery({ pr: { adopted: false, draft: false, head_sha: "abc", not_approved: false, number: 42, url: "https://github.com/octo/app/pull/42" } }),
};
const taskCard = { ...cards[2], cost_usd: 1.5, age_seconds: 420 };

/** Every route the shown pages ask for. Anything else answers {} (400 for POST is not needed). */
export async function answer(page: Page): Promise<void> {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/events/stream" || path === "/api/events") return route.abort();
    if (process.env.JO_LOG) console.log("API", path);
    const body: Record<string, unknown> | unknown[] | null =
      path === "/api/overview" ? overview({ needs_you: 2, last_event_id: 5 })
      : path === "/api/board" ? board(cards)
      : path === "/api/inbox/items" ? { items: [], needs_you: 0 }
      : path === "/api/inbox" ? { questions: [], runs: [] }
      : path === "/api/feed/unread" ? { count: 0 }
      : path === "/api/agents" ? { agents, short: [] }
      : path === "/api/task-list" ? { rows: taskRows, done_count: 2 }
      : path === "/api/pr-watches" || path.endsWith("/candidates") || path === "/api/chat/sessions" || path.startsWith("/api/linear/issues") || path.startsWith("/api/github-issues/issues") ? []
      : path === "/api/worktrees" ? worktrees
      : path === "/api/workspace/tree" ? tree
      : path === "/api/crew" ? crewView()
      : path === "/api/gate" ? gateView()
      : path === "/api/spend/controls" ? spendControls()
      : path === "/api/runs/r_1/activity" ? { events: [], next_before: null }
      : path === "/api/tasks/t_build/notebook" ? { text: "Search filters: add the status filter first, then the date range.\n", bytes: 66 }
      : path === "/api/conversation" ? { messages: [], has_more: false }
      : path === "/api/me" ? { email: "me@example.com", auth_enabled: false }
      : path === "/api/tasks/t_build" ? detail
      : path === "/api/tasks/t_build/card" ? taskCard
      : null;
    if (body === null) return route.fulfill({ status: 404, json: { detail: "not in the fixtures" } });
    return route.fulfill({ json: body });
  });
}

/** Freeze the clock, drop motion, then open `path` (under /app). */
export async function openPage(page: Page, path: string, scheme: "dark" | "light"): Promise<void> {
  await page.clock.setFixedTime(NOW);
  await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
  await answer(page);
  await page.goto(`/app${path}`);
  await page.evaluate(() => document.fonts.ready);
  await page.addStyleTag({ content: "*,*::before,*::after{animation:none!important;transition:none!important;caret-color:transparent!important}" });
}

/** 083 T8 fix round 1: the options for a full-page baseline. Fixed chrome (the
 * phone's tab bar and New task button) would land mid-page in a full-page
 * shot, so it is hidden; the live-updates dot is masked (its colour is the
 * stream's state, not the look). */
export async function fullPageShot(page: Page) {
  await page.addStyleTag({ content: ".tabbar{visibility:hidden!important}" /* 086 T4: no floating New task */ });
  return { fullPage: true, mask: [page.locator(".conn-dot")] };
}

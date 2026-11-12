// 086 T9 (spec R52): the 086 /api bodies, layered on jo-fixtures.ts. One fixed
// day, fixed data, no daemon. `answerUx` answers the 086 paths and falls back
// to the Jo look's `answer` for everything else (a Playwright route added
// later runs first; `fallback()` hands the request to the earlier one).
import type { Page, Route } from "@playwright/test";
import { NOW, answer } from "./jo-fixtures";
import { spendControls } from "../src/test/spendFixtures";
import { approvalCard, githubIssuesOff, linearOff, question, task } from "../src/test/fixtures";

const ago = (min: number) => new Date(Date.parse(NOW) - min * 60_000).toISOString();

// --- §1 the plan gate: a composed task, plan v2 asked, longer than a screen
export const PLAN_TASK = "t_plan";
export const PLAN_Q = "q_plan2";
const planLines = [
  "# Invoice export",
  "",
  "Export a month of invoices as CSV from the Billing page.",
  "",
  "## Steps",
  "",
  ...Array.from({ length: 14 }, (_, i) => `${i + 1}. Step ${i + 1}: change \`src/billing/export_${i + 1}.ts\` and add its test in \`tests/billing/test_export_${i + 1}.py\`.`),
  "",
  "## Out of scope",
  "",
  "Exports for more than one month at a time, and PDF.",
  "",
  "## Risks",
  "",
  "The CSV for a large month is slow; it streams by 500 rows.",
  "",
  "The last line of the plan: nothing hides under the bar.",
];
const planVersion = (n: number, state: string) => ({
  version: n, state, path: "docs/plans/invoice-export.md", commit: `c${n}abcdef0123456789`, blob: `b${n}`, bytes: 900, saved_at: ago(20 - n * 5),
});
const planOut = {
  approved: false, approved_by: null, asks: [], blob: "b2", commit: "c2abcdef0123456789", path: "docs/plans/invoice-export.md",
  question_id: PLAN_Q, text: planLines.join("\n"), verified: true, version: 2,
  versions: [planVersion(1, "replaced"), planVersion(2, "asked")],
};
const planTask = {
  ...task({ id: PLAN_TASK, title: "Invoice export", short_title: "Invoice export", status: "active", workflow: "composed", created_at: ago(60) }),
  runs: [], events: [], delivery: null,
};
const planQuestion = question({
  id: PLAN_Q, run_id: null, kind: "approval", created_at: ago(5),
  body: { compose: "plan", actions: ["approve", "comment", "stop"], title: "Approve the plan for Invoice export" },
});

// --- §2 the inbox's permission prompt (closed, opened) and a destructive one
export const PERM_Q = "q_perm";
export const RM_Q = "q_rm";
const permQuestion = (id: string, command: string) =>
  question({ id, run_id: "r_1", kind: "permission", created_at: ago(3), body: { tool: "Bash", input: { command }, title: "Builder wants to run a command" } });
const permCard = (id: string, over: Record<string, unknown> = {}) =>
  approvalCard({
    question_id: id, run_id: "r_1", task_id: "t_build", task_title: "Search filters", role: "build", role_label: "Builder",
    kind: "command", kind_label: "runs a command", heading: "Builder wants to run a command",
    description: "Push the branch so the PR updates.", lines: ["$ git push --force-with-lease origin sb/t_build"], created_at: ago(3),
    offer: { label: "Always allow running commands for Builder on app", kinds: ["command", "bash_write"] },
    group: '["command","build","app","claude",["command","bash_write"]]', ...over,
  });

// --- §3 Changes: one file outside the plan; a long line scrolls inside the diff
const changed = (path: string, outside: boolean | null, added = 4, deleted = 1) => ({ path, added, deleted, untracked: false, outside_plan: outside });
const changes = {
  branch: "sb/t_build", base: "abc1234", ahead: 2, behind: 0,
  files: [
    changed("docs/plans/search-filters.md", false, 12, 0),
    changed("src/search/filters.ts", false, 8, 3),
    changed("src/search/a-very-long-folder-name/with/a-deep/path/that-has-to-wrap-on-a-phone.test.ts", false, 30, 0),
    changed("src/billing/invoice.ts", true, 2, 2),
    changed("pnpm-lock.yaml", false, 40, 12),
  ],
  total: 5, commits: [], pr: null, error: null, plan: { version: 1, path: "docs/plans/search-filters.md" },
};
const DIFF = [
  "@@ -1,7 +1,8 @@",
  ' import { useQuery } from "@tanstack/react-query";',
  "-export const PAGE = 20;",
  "+export const PAGE = 50;",
  "+export const MAX_FILTERS = 8;",
  " ",
  '-export function filters(q: string) { return q.split(" "); }',
  "+export function filters(q: string) { return q.split(/\\s+/).filter(Boolean).slice(0, MAX_FILTERS); } // a long line that scrolls inside the diff, never the page",
  " export default filters;",
  "",
].join("\n");

// --- §6 Home's Spend card near its daily cap, over its weekly one
const spend = spendControls({ today_usd: 8.6, daily_usd: 10, week_usd: 61.2, weekly_usd: 50 });

// --- §7 the notification monitor
const check = (id: string, status: string, words: string) => ({ id, status, words, since: status === "fail" ? ago(4) : null });
export const HEALTH_OK = {
  status: "ok",
  checks: [
    check("configured", "ok", "Telegram is on"),
    check("reading", "ok", "Telegram replies are being read"),
    check("sending", "ok", "Telegram sends go out"),
    check("unsent", "ok", "Nothing is waiting to be sent"),
    check("unrouted", "ok", "Every question reached the notifier"),
    check("rejected", "ok", "Telegram refused nothing today"),
    check("monitor", "ok", "The notification monitor is running"),
  ],
  last_test: { item_id: "at_1", at: ago(3), sent_at: new Date(Date.parse(ago(3)) + 1200).toISOString(), seconds: 1.2, outcome: "sent", late: false },
  job_last_run: ago(1),
};
export const HEALTH_FAIL = {
  ...HEALTH_OK,
  status: "fail",
  checks: HEALTH_OK.checks.map((c) =>
    c.id === "reading" ? check("reading", "fail", "Telegram replies are not being read (last read 4 min ago)")
    : c.id === "rejected" ? check("rejected", "warn", "Telegram refused 1 message today")
    : c),
};
const integrations = {
  github: { signed_in: true, login: "octo", repos: [{ alias: "app", slug: "octo/app", push: "yes", protection: "yes", detail: "" }] },
  telegram: { configured: true, chat_bound: true, last_sent_at: ago(3) },
  mcp: [],
  accounts_href: "/settings/accounts",
};

/** The 086 world's state a spec can change: the monitor's health. */
export interface UxWorld {
  health: unknown;
  /** Status for POST /api/questions/{id}/answer (the plan gate's 409 case). */
  answerStatus: number;
}

export async function answerUx(page: Page, world: UxWorld = { health: HEALTH_OK, answerStatus: 200 }): Promise<void> {
  await answer(page);
  await page.route("**/api/**", (route: Route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (process.env.JO_LOG) console.log("UX", req.method(), path);
    if (req.method() === "POST" && path === `/api/questions/${PLAN_Q}/answer`) {
      return world.answerStatus === 200
        ? route.fulfill({ json: { ...planQuestion, status: "answered" } })
        : route.fulfill({ status: world.answerStatus, json: { detail: "This question was already answered." } });
    }
    const body: unknown =
      path === `/api/tasks/${PLAN_TASK}` ? planTask
      : path === `/api/tasks/${PLAN_TASK}/plan` ? planOut
      : path === `/api/questions/${PLAN_Q}` ? planQuestion
      : path === `/api/questions/${PERM_Q}` ? permQuestion(PERM_Q, "git push --force-with-lease origin sb/t_build")
      : path === `/api/approvals/${PERM_Q}` ? permCard(PERM_Q)
      : path === `/api/questions/${RM_Q}` ? permQuestion(RM_Q, "rm -rf build/")
      : path === `/api/approvals/${RM_Q}` ? permCard(RM_Q, { lines: ["$ rm -rf build/"], description: "Clean the old build.", destructive: true })
      : path === "/api/worktrees/detail" ? changes
      : path === "/api/worktrees/diff" ? { path: new URL(req.url()).searchParams.get("path"), diff: DIFF, binary: false, bytes: DIFF.length, truncated: false }
      : path === "/api/spend/controls" ? spend
      : path === "/api/notify/health" ? world.health
      : path === "/api/integrations" ? integrations
      : path === "/api/github" ? { configured: true, signed_in: true, login: "octo", fix: null }
      : path === "/api/linear" ? linearOff()
      : path === "/api/github-issues" ? githubIssuesOff()
      : path === "/api/mcp-installs" ? { installs: [] }
      : path === "/api/question-routing" ? { by_kind: {}, days: 7, escalated: 0, orchestrator_answered: 4, reached_operator: 2 }
      : null;
    if (body === null) return route.fallback();
    return route.fulfill({ json: body });
  });
}

/** Freeze the clock, drop motion, answer /api, then open `path` (under /app). */
export async function openUx(page: Page, path: string, scheme: "dark" | "light", world?: UxWorld): Promise<void> {
  await page.clock.setFixedTime(NOW);
  await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
  await answerUx(page, world);
  await page.goto(`/app${path}`);
  await page.evaluate(() => document.fonts.ready);
  await page.addStyleTag({ content: "*,*::before,*::after{animation:none!important;transition:none!important;caret-color:transparent!important}" });
}

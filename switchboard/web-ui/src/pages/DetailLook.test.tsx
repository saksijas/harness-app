// 083 T6: Task and Run detail in the Jo look. Ways it can fail, written first:
// 1. the task header has no StatCard row, or a card misses state, cost, age or PR,
//    or the state card shows its tone by colour alone;
// 2. the stepper is the old five stages, or the Run page has none;
// 3. the live line is missing on either page;
// 4. a page that never loaded is a bare notice with no next action, or Retry does
//    nothing; a feed that never loaded leaves no way to try again;
// 5. a task with no run says nothing.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test } from "vitest";
import type { ApiEvent } from "../api/types";
import { delivery, run, task } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { RunDetail } from "./RunDetail";
import { TaskDetail } from "./TaskDetail";

beforeEach(() => mockMatchMedia(true));

const BUILDING = {
  kind: "delivery" as const, current: "build", round: 1, round_cap: 3, reason: "building" as const,
  states: { plan: "done", build: "current", check: "waiting", review: "waiting", pr: "waiting" } as const,
};
const tool: ApiEvent = {
  id: 7, at: "2026-10-01T12:00:00Z", subject_type: "run", subject_id: "r_1", kind: "run.tool",
  data: { tool: "Bash", summary: "cargo test", tool_id: "a" },
  step: { kind: "tool", icon: "run", text: "Ran the tests", group: "run", resets_at: null },
};
const card = {
  task_id: "t_1", title: "Fix the README", state: "working", dot: "working", preview: "", preview_kind: "none",
  repo: "app", branch: null, age_seconds: 60, cost_usd: 1.5,
  primary: { label: "Open", action: "open", href: "/tasks/t_1", question_id: null, item_key: null },
  menu: [], step: null, children: [], unread: false, settled_at: null,
};
const detail = {
  ...task({ status: "active", mode: "deliver", workflow: "composed", stage: BUILDING }),
  runs: [run()],
  events: [],
  delivery: delivery({ pr: { adopted: false, draft: false, head_sha: "abc", not_approved: false, number: 42, url: "https://github.com/o/r/pull/42" } }),
};

function openTask() {
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
}

test("the task header is a StatCard row: state, cost, age and PR", async () => {
  mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "GET /api/tasks/t_1/card": () => json(card),
    "GET /api/runs/r_1/activity": () => json({ events: [tool], next_before: null }),
    "GET /api/workflows/wf_1/candidates": () => json([]),
  });
  openTask();
  const stats = (await screen.findByText("Cost")).closest(".task-stats") as HTMLElement;
  const value = (label: string) => within(stats).getByText(label).closest(".ui-stat")!.querySelector(".ui-stat-value")!.textContent;
  expect(await within(stats).findByText("$1.50")).toBeInTheDocument();
  expect(value("State")).toBe("Working");
  expect(within(stats).getByText("State").closest(".ui-stat")!.querySelector(".ui-stat-icon")).not.toBeNull();
  expect(value("Age")).toMatch(/ago|just now|\d/);
  expect(value("PR")).toBe("#42");
});

test("the task page: six-step stepper and the live line", async () => {
  mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "GET /api/runs/r_1/activity": () => json({ events: [tool], next_before: null }),
    "GET /api/workflows/wf_1/candidates": () => json([]),
  });
  openTask();
  const steps = await screen.findByRole("list", { name: "Stages" });
  expect(within(steps).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
    "Plan: done", "Approve: done", "Build: in progress", "Check: not started", "Review: not started", "PR: not started",
  ]);
  expect((await screen.findByText("cargo test", { selector: ".live-line code" })).closest("p")).toHaveTextContent(/^running cargo test/);
});

test("a task that never loaded: an empty state whose Retry loads it", async () => {
  let fail = true;
  mockApi({ "GET /api/tasks/t_1": () => (fail ? json({ detail: "database is busy" }, 500) : json(detail)) });
  openTask();
  const alert = (await screen.findByRole("heading", { name: "Couldn't load this task" })).closest("[role=alert]") as HTMLElement;
  expect(alert).toHaveTextContent("database is busy"); // announced, with the reason (p2e "a failed read" reads it by role)
  fail = false;
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", { level: 1, name: "Fix the README" })).toBeInTheDocument();
});

test("an activity feed that never loaded offers Retry; a task with no run says so", async () => {
  let fail = true;
  mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "GET /api/runs/r_1/activity": () => (fail ? json({ detail: "boom" }, 500) : json({ events: [tool], next_before: null })),
    "GET /api/workflows/wf_1/candidates": () => json([]),
  });
  openTask();
  const activity = await screen.findByRole("region", { name: "Activity" });
  expect(await within(activity).findByRole("heading", { name: "Couldn't load the activity" }, { timeout: 4000 })).toBeInTheDocument();
  fail = false;
  await userEvent.click(within(activity).getByRole("button", { name: "Retry" }));
  expect(await within(activity).findByText("Ran the tests")).toBeInTheDocument();
});

test("a task with no run yet says nothing has run", async () => {
  mockApi({ "GET /api/tasks/t_1": () => json({ ...detail, runs: [] }), "GET /api/workflows/wf_1/candidates": () => json([]) });
  openTask();
  const activity = await screen.findByRole("region", { name: "Activity" });
  expect(within(activity).getByRole("heading", { name: "Nothing has run yet." })).toBeInTheDocument();
});

function runApi(overrides = {}) {
  return mockApi({
    "GET /api/runs/r_1": () => json({ ...run(), events: [] }),
    "GET /api/tasks/t_1": () => json(detail),
    "GET /api/runs/r_1/activity": () => json({ events: [tool], next_before: null }),
    "GET /api/runs/r_1/files": () => json({ base: null, total: 0, error: null, files: [] }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    ...overrides,
  });
}

test("the run page shows the task's stepper and the live line", async () => {
  runApi();
  renderPage(<RunDetail />, { path: "/runs/r_1", route: "/runs/:runId" });
  const steps = await screen.findByRole("list", { name: "Stages" });
  expect(within(steps).getAllByRole("listitem")).toHaveLength(6);
  expect(steps.querySelector("[aria-current=step]")).toHaveAttribute("data-stage", "build");
  expect((await screen.findByText("cargo test", { selector: ".live-line code" })).closest("p")).toHaveTextContent(/^running cargo test/);
});

test("a run that never loaded: an empty state whose Retry loads it", async () => {
  let fail = true;
  runApi({ "GET /api/runs/r_1": () => (fail ? json({ detail: "database is busy" }, 500) : json({ ...run(), events: [] })) });
  renderPage(<RunDetail />, { path: "/runs/r_1", route: "/runs/:runId" });
  expect((await screen.findByRole("heading", { name: "Couldn't load this run" })).closest("[role=alert]")).not.toBeNull();
  fail = false;
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", { name: "Work" })).toBeInTheDocument();
});

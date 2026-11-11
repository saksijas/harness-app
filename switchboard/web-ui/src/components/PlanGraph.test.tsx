// 013 Task 4: a composed plan's tasks on the task page and the agent page.
// Ways it could fail: tasks out of plan order or not indented by depth; a
// state, builder link or PR link missing; a failure's reason hidden; the
// panel shown for a task whose plan has no tasks (or a 404).
import { screen, within } from "@testing-library/react";
import { beforeEach, expect, it } from "vitest";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { PlanGraph } from "./PlanGraph";

beforeEach(() => mockMatchMedia(true));

const t = (key: string, state: string, depends_on: string[], depth: number, extra = {}) => ({
  key,
  title: `Task ${key}`,
  state,
  depends_on,
  base_key: depends_on[0] ?? null,
  depth,
  agent_id: null,
  branch: null,
  pr_number: null,
  pr_url: null,
  why: null,
  started_at: null,
  built_at: null,
  ...extra,
});

const PLAN = {
  task_id: "t_1",
  tasks: [
    t("A", "merged", [], 0, { agent_id: "t_a", pr_number: 11, pr_url: "https://github.com/o/app/pull/11" }),
    t("B", "building", ["A"], 1, { agent_id: "t_b" }),
    t("C", "failed", ["A"], 1, { why: "not pushed: a secret" }),
    t("D", "pending", ["B"], 2),
  ],
  stats: {
    task_id: "t_1", title: "Login", tasks: 4, built: 1, merged: 1, finished: false,
    started_at: "2026-11-04T10:00:00+00:00", ended_at: null, wall_min: 42, serial_min: 70,
    tokens: 9000, tokens_per_merged_pr: 9000,
  },
};

it("lists the plan's tasks in order, indented, with state, builder and PR", async () => {
  mockApi({ "GET /api/tasks/t_1/plan-tasks": () => json(PLAN) });
  renderPage(<PlanGraph taskId="t_1" />);
  const panel = await screen.findByRole("region", { name: "Plan tasks" });
  const items = within(panel).getAllByRole("listitem");
  expect(items.map((li) => li.querySelector("strong")?.textContent)).toEqual(["A", "B", "C", "D"]);
  expect(items.map((li) => li.style.paddingInlineStart)).toEqual(["0px", "20px", "20px", "40px"]);
  const [a, b, c, d] = items as [HTMLElement, HTMLElement, HTMLElement, HTMLElement];
  expect(a.textContent).toContain("merged");
  expect(within(a).getByRole("link", { name: "#11" }).getAttribute("href")).toBe("https://github.com/o/app/pull/11");
  expect(within(b).getByRole("link", { name: "builder" }).getAttribute("href")).toBe("/agents/t_b");
  expect(c.textContent).toContain("not pushed: a secret");
  expect(d.textContent).toContain("after B");
  expect(panel.textContent).toContain("Running for 42 min");
  expect(panel.textContent).toContain("about 70 min");
});

it("shows nothing for a plan without tasks or a missing one", async () => {
  mockApi({ "GET /api/tasks/t_1/plan-tasks": () => json({ task_id: "t_1", tasks: [], stats: null }) });
  renderPage(<PlanGraph taskId="t_1" />);
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByRole("region", { name: "Plan tasks" })).toBeNull();
  mockApi({});
  renderPage(<PlanGraph taskId="t_2" />);
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByRole("region", { name: "Plan tasks" })).toBeNull();
});

// 076b: a plan task Core reviews before its PR shows its state label
it("shows a reviewing task's state", async () => {
  const plan = { ...PLAN, tasks: [t("A", "reviewing", [], 0, { agent_id: "t_a" })] };
  mockApi({ "GET /api/tasks/t_1/plan-tasks": () => json(plan) });
  renderPage(<PlanGraph taskId="t_1" />);
  const panel = await screen.findByRole("region", { name: "Plan tasks" });
  const chip = within(panel).getByText("reviewing");
  expect(chip.className).toContain("waiting");
});

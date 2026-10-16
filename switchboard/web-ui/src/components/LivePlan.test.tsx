/*
 * Plan docs PR. Failure modes (written before the code):
 * 1. The live plan is rendered as Markdown or HTML (it is agent-written).
 * 2. Open docs PR publishes without a confirm, or Keep it still publishes.
 * 3. A refusal (409: no github, a secret) is swallowed instead of shown.
 * 4. A task that already has a docs PR shows no PR row, or offers "Open" (a
 *    second PR) instead of "Update".
 * 5. A code-mode task asks for a live plan or gains an empty section.
 * 6. The run page's Result still says "No changes yet" for a plan-mode run
 *    with a plan.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test } from "vitest";
import { run, task } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { RunDetail } from "../pages/RunDetail";
import { TaskDetail } from "../pages/TaskDetail";

beforeEach(() => mockMatchMedia(true));

const PLAN = "# Export <img src=x onerror=alert(1)>\n\n**Step 1**: add the route.\n";
const planTask = { ...task({ status: "active", mode: "plan" }), runs: [run({ status: "idle", role: "plan" })], events: [] };
const docsPr = {
  number: 7,
  url: "https://github.com/octo/app/pull/7",
  draft: true,
  branch: "sb/t_1-plan",
  path: "docs/plans/2026-10-05-export.md",
  title: "Export",
  committed: true,
};

function openTask() {
  return renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
}

test("the live plan is plain text, and Open docs PR asks first", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => json(planTask),
    "GET /api/tasks/t_1/plan/live": () => json({ text: PLAN, sha256: "a".repeat(64), bytes: PLAN.length }),
    "POST /api/tasks/t_1/plan/docs-pr": () => json(docsPr),
  });
  const { container } = openTask();
  const pre = await screen.findByLabelText("Plan text");
  expect(pre.textContent).toBe(PLAN);
  expect(container.querySelector("img")).toBeNull();
  expect(container.querySelector("strong")).toBeNull();
  const posts = () => calls.filter((c) => c.method === "POST");

  await userEvent.click(screen.getByRole("button", { name: "Open docs PR" }));
  const dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent("Open a docs PR?");
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(posts()).toHaveLength(0);

  await userEvent.click(screen.getByRole("button", { name: "Open docs PR" }));
  const again = await screen.findByRole("alertdialog");
  await userEvent.click(within(again).getByRole("button", { name: "Open docs PR" }));
  await waitFor(() => expect(posts().map((c) => c.path)).toEqual(["/api/tasks/t_1/plan/docs-pr"]));
});

test("a refusal is shown in plain words", async () => {
  const detail = "Repo app has no github: in repos.yaml, so there is nowhere to open a docs PR.";
  mockApi({
    "GET /api/tasks/t_1": () => json(planTask),
    "GET /api/tasks/t_1/plan/live": () => json({ text: PLAN, sha256: "a".repeat(64), bytes: 10 }),
    "POST /api/tasks/t_1/plan/docs-pr": () => json({ detail }, 409),
  });
  openTask();
  await userEvent.click(await screen.findByRole("button", { name: "Open docs PR" }));
  await userEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Open docs PR" }));
  expect(await screen.findByText(new RegExp("has no github"))).toBeInTheDocument();
});

test("a task with a docs PR shows its row and offers Update", async () => {
  mockApi({
    "GET /api/tasks/t_1": () => json({ ...planTask, docs_pr: docsPr }),
    "GET /api/tasks/t_1/plan/live": () => json({ text: PLAN, sha256: "a".repeat(64), bytes: 10 }),
  });
  openTask();
  const row = await screen.findByTestId("pr-row");
  expect(row).toHaveTextContent("#7");
  expect(row).toHaveTextContent("Draft");
  expect(await screen.findByRole("button", { name: "Update docs PR" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Open docs PR" })).toBeNull();
});

test("a code-mode task never asks for a live plan", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => json({ ...task({ status: "active" }), runs: [run({ status: "idle" })], events: [] }),
  });
  openTask();
  await screen.findByRole("list", { name: "Runs" });
  expect(calls.some((c) => c.path.endsWith("/plan/live"))).toBe(false);
  expect(screen.queryByRole("button", { name: "Open docs PR" })).toBeNull();
});

test("the run page's Result shows the plan instead of No changes yet", async () => {
  mockApi({
    "GET /api/runs/r_1": () => json({ ...run({ status: "idle", role: "plan" }), events: [] }),
    "GET /api/tasks/t_1": () => json(planTask),
    "GET /api/tasks/t_1/plan/live": () => json({ text: PLAN, sha256: "a".repeat(64), bytes: 10 }),
    "GET /api/runs/r_1/activity": () => json({ events: [], next_before: null }),
    "GET /api/runs/r_1/files": () => json({ base: "abc", total: 0, error: null, files: [] }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
  });
  const { container } = renderPage(<RunDetail />, { path: "/runs/r_1", route: "/runs/:runId" });
  const pre = await screen.findByLabelText("Plan text");
  expect(pre.textContent).toBe(PLAN);
  expect(container.querySelector("img")).toBeNull();
  expect(screen.queryByText("No changes yet.")).toBeNull();
});

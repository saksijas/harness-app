/*
 * Failure modes for the plan page (M4 Task 19, written first; 031 Task 14:
 * B replaced Deliver, so the page is read-only):
 * 1. Plan Markdown with raw HTML or javascript: links becomes markup.
 * 2. An earlier version cannot be read.
 * 3. The page offers a decision (Approve, Edit, Request changes, Cancel
 *    delivery), even at a pending gate from before, that can only fail.
 * 4. A manual task (no delivery) crashes the page.
 */
import { act, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { delivery, output, question, task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { PlanPage } from "./PlanPage";

const gate = question({
  id: "q_1",
  run_id: null,
  kind: "approval",
  workflow_id: "wf_1",
  body: { gate: "plan", plan_output_id: "so_2", actions: ["approve", "request_changes", "cancel"] },
});

const wf = (over = {}) =>
  delivery({
    status: "waiting_operator",
    latest_plan_id: "so_2",
    question_id: "q_1",
    questions: [gate],
    ...over,
  });

const plan = (id: string, version: number, text: string) =>
  output({ id, step_id: "st_2", version, text });

const detail = (d: unknown) => json({ ...task({ id: "t_1" }), runs: [], events: [], delivery: d });

const page = () =>
  renderPage(<PlanPage />, { path: "/tasks/t_1/plan", route: "/tasks/:taskId/plan" });

test("the plan renders as text; an earlier version is a tap away; no decision is offered", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () =>
      detail(
        wf({
          plans: [
            { id: "so_1", step_id: "st_1", version: 1, author: "agent", sha256: "1".repeat(64), summary_plain: "", created_at: "2026-10-01T12:00:00+00:00", mockups: [] },
            { id: "so_2", step_id: "st_2", version: 2, author: "agent", sha256: "2".repeat(64), summary_plain: "", created_at: "2026-10-01T12:00:00+00:00", mockups: [] },
          ],
        }),
      ),
    "GET /api/workflows/wf_1/outputs/so_2": () =>
      json(plan("so_2", 2, "# Health\n<img src=x onerror=alert(1)>\n[x](javascript:alert(1))")),
    "GET /api/workflows/wf_1/outputs/so_1": () => json(plan("so_1", 1, "# Older")),
  });
  page();
  expect(await screen.findByRole("heading", { name: "Plan v2" })).toBeInTheDocument();
  expect(await screen.findByText(/<img src=x onerror=alert\(1\)>/)).toBeInTheDocument();
  expect(document.querySelector("img")).toBeNull();
  expect(document.querySelector('a[href^="javascript"]')).toBeNull();
  for (const name of ["Approve", "Request changes", "Edit", "Cancel delivery"]) {
    expect(screen.queryByRole("button", { name })).toBeNull();
  }
  expect(screen.queryByRole("group", { name: "Plan decision" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Plan v1" }));
  expect(await screen.findByRole("heading", { name: "Plan v1" })).toBeInTheDocument();
  expect(calls.some((c) => c.method !== "GET")).toBe(false);
});

test("an approved plan says so, with no action bar", async () => {
  mockApi({
    "GET /api/tasks/t_1": () =>
      detail(
        wf({
          status: "active",
          question_id: null,
          approved_plan_id: "so_2",
          questions: [{ ...gate, status: "answered" }],
        }),
      ),
    "GET /api/workflows/wf_1/outputs/so_2": () => json(plan("so_2", 2, "# Plan two")),
  });
  page();
  expect(await screen.findByRole("heading", { name: "Plan v2" })).toBeInTheDocument();
  expect(screen.getByText(/Approved/)).toBeInTheDocument();
  for (const name of ["Approve", "Request changes", "Edit", "Cancel delivery"]) {
    expect(screen.queryByRole("button", { name })).toBeNull();
  }
});

test("a manual task has no plan page", async () => {
  mockApi({ "GET /api/tasks/t_1": () => detail(null) });
  page();
  expect(await screen.findByText("This task is not a delivery.")).toBeInTheDocument();
});

// P2e final fix: a failed refetch kept nothing; the plan stays with a notice above it.
test("a failed refetch keeps the plan on screen under an error notice with Retry", async () => {
  let fail = false;
  mockApi({
    "GET /api/tasks/t_1": () => (fail ? json({ detail: "boom" }, 500) : detail(wf())),
    "GET /api/workflows/wf_1/outputs/so_2": () => json(plan("so_2", 2, "# Health check")),
  });
  const { client } = page();
  expect(await screen.findByRole("heading", { level: 1, name: "Plan v2" })).toBeInTheDocument();
  fail = true;
  await act(async () => {
    await client.refetchQueries();
  });
  expect(await screen.findByRole("button", { name: /Retry/ })).toBeInTheDocument();
  expect(screen.getByRole("heading", { level: 1, name: "Plan v2" })).toBeInTheDocument();
});

/*
 * M4L Task 12: where the Linear pieces sit in the pages.
 *
 * Failure modes, written before the wiring:
 * 1. The inbox says "Nothing waits on you." while a Linear issue waits for
 *    Start, or shows a Linear section (or an error) while Linear is off.
 * 2. The task page of a Linear delivery does not say "From Linear ENG-1";
 *    a manual task or a form delivery shows a Linear block.
 * 3. A Retry does not refresh the task (the op row keeps saying failed).
 * 4. The plan page hides the changed banner (the operator approves a plan
 *    made from an old brief without knowing).
 * 5. New task's From Linear sends something other than {issue, start}, starts
 *    when Start is unticked, or loses the API's 409/422 message; it shows
 *    while Linear is off.
 * 6. A live `linear.*` event refreshes nothing (the inbox and the task page
 *    stay stale until reload).
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { keys, linearKeys } from "../api/queries";
import { App } from "../App"; // repolish Task 15
import { keysFor } from "../live/LiveEvents";
import {
  delivery,
  event,
  linearIssue,
  linearLink,
  linearOff,
  linearOp,
  linearStatus,
  output,
  question,
  task,
} from "../test/fixtures";
import { json, mockApi, renderApp, renderPage, mockMatchMedia } from "../test/utils"; // repolish Task 15: renderApp
import { NewTask } from "./NewTask";
import { PlanPage } from "./PlanPage";
import { TaskDetail } from "./TaskDetail";


// repolish Task 15: the inbox is the one list at /inbox (pages/Inbox.tsx);
// "Nothing waits on you." became its zero state "Nothing needs you.".
test("inbox: a Linear issue waiting for Start is in Needs you", async () => {
  renderApp(<App />, {
    route: "/" /* P2e Task 5: the Inbox is Home */,
    routes: { "GET /api/linear/issues": () => json([linearIssue()]) },
  });
  const needs = await screen.findByRole("region", { name: "Needs you" });
  const linear = await within(needs).findByRole("region", { name: "From Linear" });
  expect(within(linear).getByRole("button", { name: "Start ENG-1" })).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByText("Nothing needs you.")).toBeNull());
});

test("inbox: Linear off, the inbox is as before", async () => {
  renderApp(<App />, {
    route: "/" /* P2e Task 5: the Inbox is Home */,
    routes: { "GET /api/linear/issues": () => json({ detail: "Linear is off" }, 409) },
  });
  expect(await screen.findByText("Nothing needs you.")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "From Linear" })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});
// end repolish Task 15

const detail = (over: Record<string, unknown> = {}) =>
  json({ ...task({ id: "t_1", linear_id: "uuid-1" }), runs: [], events: [], ...over });

test("task page: From Linear ENG-1; Retry refreshes the task", async () => {
  mockMatchMedia(true); // P2e Task 4: the Linear block is in Details (a column on a desktop)
  let reads = 0;
  const calls = mockApi({
    "GET /api/tasks/t_1": () => {
      reads += 1;
      const state = reads === 1 ? "failed" : "pending";
      return detail({ linear: linearLink({ ops: [linearOp({ id: "lop_2", state })] }) });
    },
    "POST /api/linear/ops/lop_2/retry": () => json(linearOp({ id: "lop_2", state: "pending" })),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  const linear = await screen.findByRole("region", { name: "Linear" });
  expect(linear).toHaveTextContent("From Linear ENG-1");
  await userEvent.click(within(linear).getByRole("button", { name: /^Retry/ }));
  await waitFor(() => expect(linear).toHaveTextContent("comment: plan approved · pending"));
  expect(calls.filter((c) => c.method === "POST" && !c.path.endsWith("/ack")) /* Pair Task 16: not the ack */).toHaveLength(1);
});

test("task page: no Linear block without a Linear link", async () => {
  mockApi({ "GET /api/tasks/t_1": () => detail() });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("heading", { name: "Fix the README" });
  expect(screen.queryByRole("region", { name: "Linear" })).toBeNull();
  expect(screen.queryByText(/From Linear/)).toBeNull();
});

test("plan page: the changed banner above the plan, without the ops", async () => {
  const gate = question({
    id: "q_1",
    run_id: null,
    kind: "approval",
    workflow_id: "wf_1",
    body: { gate: "plan", plan_output_id: "so_1", actions: ["approve"] },
  });
  mockApi({
    "GET /api/tasks/t_1": () =>
      detail({
        delivery: delivery({
          status: "waiting_operator",
          latest_plan_id: "so_1",
          question_id: "q_1",
          questions: [gate],
        }),
        linear: linearLink({
          changes: ["description", "comments: +2"],
          ops: [linearOp({ state: "failed" })],
        }),
      }),
    "GET /api/workflows/wf_1/outputs/so_1": () => json(output({ id: "so_1", version: 1, text: "# Plan" })),
  });
  renderPage(<PlanPage />, { path: "/tasks/t_1/plan", route: "/tasks/:taskId/plan" });
  const linear = await screen.findByRole("region", { name: "Linear" });
  expect(within(linear).getByRole("status")).toHaveTextContent("(description, 2 new comments)");
  expect(within(linear).queryByRole("button")).toBeNull();
  // 031 Task 14: the plan page is read-only
  expect(await screen.findByRole("heading", { name: "Plan v1" })).toBeInTheDocument();
  expect(screen.queryByRole("group", { name: "Plan decision" })).toBeNull();
});

const newTaskRoutes = {
  "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
  "GET /api/personas": () => json([]),
};

const newTask = () => renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });

test("new task: From Linear sends {issue, start} and opens the task", async () => {
  const calls = mockApi({
    ...newTaskRoutes,
    "GET /api/linear": () => json(linearStatus()),
    "POST /api/linear/deliver": () =>
      json({ ...task({ id: "t_9", linear_id: "uuid-7" }), note: null, refused: null }, 201),
  });
  newTask();
  const section = await screen.findByRole("region", { name: "From Linear" });
  const start = within(section).getByRole("checkbox", { name: "Start now" });
  expect(start).toBeChecked();
  const deliver = within(section).getByRole("button", { name: "Deliver from Linear" });
  expect(deliver).toBeDisabled();
  await userEvent.type(within(section).getByLabelText("Linear issue"), "  ENG-7 ");
  await userEvent.click(deliver);
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/tasks/t_9"));
  expect(calls.find((c) => c.path === "/api/linear/deliver")?.body).toEqual({
    issue: "ENG-7",
    start: true,
  });
});

test("new task: From Linear without Start; refusals as returned", async () => {
  let answer = 0;
  const calls = mockApi({
    ...newTaskRoutes,
    "GET /api/linear": () => json(linearStatus()),
    "POST /api/linear/deliver": () => {
      answer += 1;
      return answer === 1
        ? json(
            {
              detail: {
                reason: "OPS-3 is in team OPS, which maps to no repository",
                fix: "add linear_team: OPS to a repo",
                message: "OPS-3 is in team OPS, which maps to no repository; fix: add linear_team: OPS to a repo",
              },
            },
            422,
          )
        : json({ detail: "ENG-7 was already delivered as task t_4" }, 409);
    },
  });
  newTask();
  const section = await screen.findByRole("region", { name: "From Linear" });
  await userEvent.click(within(section).getByRole("checkbox", { name: "Start now" }));
  await userEvent.type(within(section).getByLabelText("Linear issue"), "OPS-3");
  await userEvent.click(within(section).getByRole("button", { name: "Deliver from Linear" }));
  expect(await within(section).findByRole("alert")).toHaveTextContent(
    "OPS-3 is in team OPS, which maps to no repositoryFix: add linear_team: OPS to a repo",
  );
  expect(calls.find((c) => c.path === "/api/linear/deliver")?.body).toEqual({
    issue: "OPS-3",
    start: false,
  });
  await userEvent.click(within(section).getByRole("button", { name: "Deliver from Linear" }));
  await waitFor(() =>
    expect(within(section).getByRole("alert")).toHaveTextContent(
      "ENG-7 was already delivered as task t_4",
    ),
  );
});

test("new task: no From Linear while Linear is off", async () => {
  mockApi({ ...newTaskRoutes, "GET /api/linear": () => json(linearOff()) });
  newTask();
  await screen.findByRole("option", { name: "app (main)" });
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByRole("region", { name: "From Linear" })).toBeNull();
});

test("a live linear event refreshes the Linear views, tasks and the inbox", () => {
  const stale = keysFor(event({ subject_type: "linear", subject_id: "uuid-1", kind: "linear.op" }));
  expect(stale).toContainEqual(linearKeys.all);
  expect(stale).toContainEqual(keys.tasks);
  expect(stale).toContainEqual(keys.inbox);
});

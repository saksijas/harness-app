/*
 * P2b Task 10: where the GitHub pieces sit in the pages.
 *
 * Failure modes, written before the wiring:
 * 1. Home says "Nothing needs you." while a GitHub issue waits for Start.
 * 2. The task page of a GitHub delivery does not say "From GitHub acme/web#12";
 *    a task without an issue shows a GitHub block.
 * 3. Retry does not refresh the task.
 * 4. The plan page hides the changed banner.
 * 5. New task's From GitHub issue sends anything but {issue, start}, starts
 *    when Start now is unticked, loses the API's message, or shows while off.
 * 6. A live gh_issue.* or github_issue.* (comment op) event refreshes nothing.
 * 7. The issue text (the task body) is shown as anything but plain text (R18).
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { ghIssueKeys, keys } from "../api/queries";
import { App } from "../App";
import { keysFor } from "../live/LiveEvents";
import {
  delivery,
  event,
  githubIssue,
  githubIssueLink,
  githubIssueOp,
  githubIssuesOff,
  githubIssuesStatus,
  linearIssue,
  output,
  question,
  task,
} from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderApp, renderPage } from "../test/utils";
import { NewTask } from "./NewTask";
import { PlanPage } from "./PlanPage";
import { TaskDetail } from "./TaskDetail";

test("Home: a GitHub issue waiting for Start is in Needs you", async () => {
  renderApp(<App />, {
    route: "/",
    routes: { "GET /api/github-issues/issues": () => json([githubIssue()]) },
  });
  const needs = await screen.findByRole("region", { name: "Needs you" });
  const gh = await within(needs).findByRole("region", { name: "From GitHub" });
  expect(within(gh).getByRole("button", { name: "Start acme/web#12" })).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByText("Nothing needs you.")).toBeNull());
});

test("Home: Needs you counts the GitHub and Linear intake items waiting for the operator (R26)", async () => {
  renderApp(<App />, {
    route: "/",
    routes: {
      "GET /api/github-issues/issues": () =>
        json([githubIssue(), githubIssue({ node_id: "I_acme_web_13", number: 13, ref: "acme/web#13" })]),
      "GET /api/linear/issues": () => json([linearIssue()]),
    },
  });
  const needs = await screen.findByRole("region", { name: "Needs you" });
  await waitFor(() =>
    expect(within(needs).getByRole("heading", { name: /Needs you/ })).toHaveTextContent("Needs you · 3"),
  );
});

test("Home: GitHub off, Home is as before", async () => {
  renderApp(<App />, {
    route: "/",
    routes: { "GET /api/github-issues/issues": () => json({ detail: "off" }, 409) },
  });
  expect(await screen.findByText("Nothing needs you.")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "From GitHub" })).toBeNull();
});

const detail = (over: Record<string, unknown> = {}) =>
  json({ ...task({ id: "t_1" }), runs: [], events: [], ...over });

test("task page: From GitHub acme/web#12; Retry refreshes the task; the body is text", async () => {
  mockMatchMedia(true);
  let reads = 0;
  const calls = mockApi({
    "GET /api/tasks/t_1": () => {
      reads += 1;
      const state = reads === 1 ? "failed" : "pending";
      return detail({
        body: "<b>issue text</b>",
        github_issue: githubIssueLink({ ops: [githubIssueOp({ id: "gop_2", state })] }),
      });
    },
    "POST /api/github-issues/ops/gop_2/retry": () =>
      json(githubIssueOp({ id: "gop_2", state: "pending" })),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  const badge = await screen.findByRole("region", { name: "GitHub issue" });
  expect(badge).toHaveTextContent("From GitHub acme/web#12");
  await userEvent.click(within(badge).getByRole("button", { name: /^Retry/ }));
  await userEvent.click(await screen.findByRole("button", { name: "Post it again" }));
  await waitFor(() => expect(within(badge).queryByRole("button", { name: /^Retry/ })).toBeNull());
  expect(calls.some((c) => c.path === "/api/github-issues/ops/gop_2/retry")).toBe(true);
  expect(document.querySelector(".brief-text b")).toBeNull();
});

test("task page: no issue, no GitHub block", async () => {
  mockMatchMedia(true);
  mockApi({ "GET /api/tasks/t_1": () => detail() });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("heading", { level: 1 });
  expect(screen.queryByRole("region", { name: "GitHub issue" })).toBeNull();
});

test("plan page: the changed banner shows, the ops do not", async () => {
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
        github_issue: githubIssueLink({ changes: ["body"], ops: [githubIssueOp({ state: "failed" })] }),
      }),
    "GET /api/workflows/wf_1/outputs/so_1": () =>
      json(output({ id: "so_1", version: 1, text: "# Plan" })),
  });
  renderPage(<PlanPage />, { path: "/tasks/t_1/plan", route: "/tasks/:taskId/plan" });
  const badge = await screen.findByRole("region", { name: "GitHub issue" });
  expect(within(badge).getByRole("status")).toHaveTextContent("(body)");
  expect(within(badge).queryByRole("button")).toBeNull();
});

const newTaskRoutes = {
  "GET /api/repos": () => json([{ alias: "web", default_branch: "main" }]),
  "GET /api/personas": () => json([]),
};
const newTask = () => renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });

test("New task: From GitHub issue sends {issue, start} and opens the task", async () => {
  const calls = mockApi({
    ...newTaskRoutes,
    "GET /api/github-issues": () => json(githubIssuesStatus()),
    "POST /api/github-issues/deliver": () =>
      json({ ...task({ id: "t_7" }), note: null, refused: null }, 201),
  });
  newTask();
  const section = await screen.findByRole("region", { name: "From GitHub issue" });
  const start = within(section).getByRole("checkbox", { name: "Start now" });
  expect(start).toBeChecked();
  const deliver = within(section).getByRole("button", { name: "Deliver from GitHub" });
  expect(deliver).toBeDisabled();
  await userEvent.type(within(section).getByLabelText("GitHub issue"), " acme/web#12 ");
  await userEvent.click(start);
  await userEvent.click(deliver);
  await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("/tasks/t_7"));
  expect(calls.find((c) => c.path === "/api/github-issues/deliver")?.body).toEqual({
    issue: "acme/web#12",
    start: false,
  });
});

test("New task: a 422 refusal shows its reason and fix", async () => {
  mockApi({
    ...newTaskRoutes,
    "GET /api/github-issues": () => json(githubIssuesStatus()),
    "POST /api/github-issues/deliver": () =>
      json({ detail: { reason: "acme/web takes no issues", fix: "turn it on", message: "x" } }, 422),
  });
  newTask();
  const section = await screen.findByRole("region", { name: "From GitHub issue" });
  await userEvent.type(within(section).getByLabelText("GitHub issue"), "acme/web#12");
  await userEvent.click(within(section).getByRole("button", { name: "Deliver from GitHub" }));
  expect(await within(section).findByText(/acme\/web takes no issues/)).toBeInTheDocument();
  expect(section).toHaveTextContent("Fix: turn it on");
});

test("New task: GitHub off hides From GitHub issue", async () => {
  const calls = mockApi({ ...newTaskRoutes, "GET /api/github-issues": () => json(githubIssuesOff()) });
  newTask();
  await waitFor(() => expect(calls.some((c) => c.path === "/api/github-issues")).toBe(true));
  await new Promise((r) => setTimeout(r, 30));
  expect(screen.queryByRole("region", { name: "From GitHub issue" })).toBeNull();
});

test("a live gh_issue event (a row or a comment op) refreshes the GitHub views, the inbox and the tasks", () => {
  for (const kind of ["gh_issue.intake", "gh_issue.op"]) {
    const stale = keysFor(event({ subject_type: "gh_issue", subject_id: "I_1", kind }));
    expect(stale).toContainEqual(ghIssueKeys.all);
    expect(stale).toContainEqual(keys.inbox);
    expect(stale).toContainEqual(keys.tasks);
  }
  expect(keysFor(event({ subject_type: "github_issue", subject_id: "I_1" }))).not.toContainEqual(
    ghIssueKeys.all,
  );
});

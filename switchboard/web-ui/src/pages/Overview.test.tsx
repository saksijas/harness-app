import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { activeRun, event, overview, question, task } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Overview } from "./Overview";

const data = overview({
  runs: [
    activeRun({
      id: "r_1",
      title: "Fix the README",
      latest: event({ kind: "run.tool", data: { tool: "Bash", summary: "npm test" } }),
    }),
    activeRun({ id: "r_2", title: "Add a changelog", status: "waiting", pending_question_id: "q_9" }),
  ],
  queue: [task({ id: "t_a", title: "First" }), task({ id: "t_b", title: "Second" })],
  drafts: [task({ id: "t_d", title: "Someday", status: "draft" })],
  pending_questions: 1,
});

test("shows every agent with its latest activity and waiting questions", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Overview />);
  expect(await screen.findByText("Fix the README")).toBeInTheDocument();
  expect(screen.getByLabelText("Latest activity of Fix the README")).toHaveTextContent(
    "Running a command",
  );
  expect(screen.getByRole("link", { name: "Review and approve" })).toHaveAttribute(
    "href",
    "/questions/q_9",
  );
  // Not a count: "Needs you" leaves failures out, so a number here would disagree.
  expect(screen.getByRole("link", { name: "All questions" })).toHaveAttribute("href", "/questions");
});

test("live events refresh the overview", async () => {
  const calls = mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Overview />);
  await screen.findByText("Fix the README");
  act(() => latestSource().emit(event({ id: 11, kind: "run.message" })));
  await waitFor(() =>
    expect(calls.filter((c) => c.path === "/api/overview")).toHaveLength(2),
  );
});

test("/ focuses the filter, j/k select, Enter opens the run", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Overview />, { path: "/", route: "/" });
  await screen.findByText("Fix the README");
  await userEvent.keyboard("/");
  expect(screen.getByLabelText("Filter runs")).toHaveFocus();
  await userEvent.keyboard("changelog");
  expect(screen.queryByText("Fix the README")).toBeNull();
  await userEvent.keyboard("{Escape}");
  await userEvent.clear(screen.getByLabelText("Filter runs"));
  screen.getByLabelText("Filter runs").blur();
  await userEvent.keyboard("jk");
  screen.getByRole("button", { name: "Queue" }).focus();
  await userEvent.keyboard("{Enter}"); // activates the focused button instead
  expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
  screen.getByRole("button", { name: "Queue" }).blur();
  // agents-panel: the run waiting on you sorts first, so row two is r_1.
  await userEvent.keyboard("j{Enter}");
  expect(screen.getByTestId("location")).toHaveTextContent("/runs/r_1");
});

test("Enter with nothing selected opens nothing; no row starts selected", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  const view = renderPage(<Overview />, { path: "/", route: "/" });
  await screen.findByText("Fix the README");
  expect(view.container.querySelector(".runs li.selected")).toBeNull();
  await userEvent.keyboard("{Enter}");
  expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
  await userEvent.keyboard("j");
  expect(view.container.querySelector(".runs li.selected")).toHaveTextContent("Add a changelog");
  await userEvent.keyboard("{Enter}");
  expect(screen.getByTestId("location")).toHaveTextContent("/runs/r_2");
});

test("an untitled run's activity is labelled by its id", async () => {
  mockApi({
    "GET /api/overview": () => json(overview({ runs: [activeRun({ id: "r_7", title: "" })] })),
  });
  renderPage(<Overview />);
  expect(await screen.findByLabelText("Latest activity of r_7")).toBeInTheDocument();
});

test("reordering the queue posts the new order and shows it at once", async () => {
  let release: () => void = () => {};
  const calls = mockApi({
    "GET /api/overview": () => json(data),
    "POST /api/queue/reorder": () =>
      new Promise((resolve) => {
        release = () => resolve(json({ queue: [data.queue[1], data.queue[0]] }));
      }),
  });
  renderPage(<Overview />);
  await screen.findByText("First");
  await userEvent.click(screen.getByRole("button", { name: "Move Second up" }));
  const queue = screen.getByRole("list", { name: "Queue" });
  expect(queue.textContent?.indexOf("Second")).toBeLessThan(queue.textContent?.indexOf("First") ?? 0);
  expect(calls.find((c) => c.path === "/api/queue/reorder")?.body).toEqual({
    task_ids: ["t_b", "t_a"],
  });
  release();
});

test("a draft can be queued", async () => {
  const calls = mockApi({
    "GET /api/overview": () => json(data),
    "POST /api/tasks/t_d/queue": () => json(task({ id: "t_d", status: "queued" })),
  });
  renderPage(<Overview />);
  await userEvent.click(await screen.findByRole("button", { name: "Queue" }));
  await waitFor(() => expect(calls.some((c) => c.path === "/api/tasks/t_d/queue")).toBe(true));
});

// The one inbox (roadmap): Needs you / Ready to inspect / Failures, with the
// queue and drafts beside it on the same page.
const inboxOverview = overview({
  runs: [
    activeRun({ id: "r_w", title: "Needs a push", status: "waiting", pending_question_id: "q_p" }),
    activeRun({ id: "r_i", title: "Finished docs", status: "idle" }),
    activeRun({ id: "r_f", title: "Broke the build", status: "failed", pending_question_id: "q_f" }),
    activeRun({ id: "r_x", title: "Crashed quietly", status: "failed" }),
    activeRun({ id: "r_r", title: "Still going", status: "running" }),
  ],
  queue: [task({ id: "t_q", title: "Queued one" })],
  drafts: [task({ id: "t_d", title: "Someday", status: "draft" })],
  pending_questions: 2,
});
const inboxData = {
  questions: [
    question({ id: "q_p", run_id: "r_w", body: { tool: "Bash", title: "Claude wants to push" } }),
    question({ id: "q_f", run_id: "r_f", kind: "failure", body: { error: "crash", actions: ["retry", "stop"] } }),
  ],
  runs: [],
};

test("the inbox groups what needs the operator, beside the queue and drafts", async () => {
  mockApi({
    "GET /api/overview": () => json(inboxOverview),
    "GET /api/inbox": () => json(inboxData),
  });
  renderPage(<Overview />);
  const needs = await screen.findByRole("region", { name: "Needs you" });
  const link = await within(needs).findByRole("link", { name: /Claude wants to push/ });
  expect(link).toHaveAttribute("href", "/questions/q_p");
  expect(needs).toHaveTextContent("Needs a push");

  const ready = screen.getByRole("region", { name: "Ready to inspect" });
  expect(within(ready).getByRole("link", { name: "Finished docs" })).toHaveAttribute("href", "/runs/r_i");
  expect(ready).not.toHaveTextContent("Still going");

  const failures = screen.getByRole("region", { name: "Failures" });
  // A failed run with a failure question appears once, as that question.
  expect(within(failures).getByRole("link", { name: /Run failed/ })).toHaveAttribute(
    "href",
    "/questions/q_f",
  );
  expect(within(failures).getAllByText(/Broke the build/)).toHaveLength(1);
  expect(within(failures).getByRole("link", { name: "Crashed quietly" })).toHaveAttribute(
    "href",
    "/runs/r_x",
  );
  expect(needs).not.toHaveTextContent("Run failed");

  expect(screen.getByRole("list", { name: "Queue" })).toHaveTextContent("Queued one");
  expect(screen.getByRole("link", { name: "Someday" })).toHaveAttribute("href", "/tasks/t_d");
});

test("empty groups say so", async () => {
  mockApi({
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
  });
  renderPage(<Overview />);
  expect(await screen.findByText("Nothing waits on you.")).toBeInTheDocument();
  expect(screen.getByText("Nothing to inspect.")).toBeInTheDocument();
  expect(screen.getByText("No failures.")).toBeInTheDocument();
});

test("the inbox never answers: a and d send nothing", async () => {
  const calls = mockApi({
    "GET /api/overview": () => json(inboxOverview),
    "GET /api/inbox": () => json(inboxData),
  });
  renderPage(<Overview />);
  await screen.findByRole("link", { name: /Claude wants to push/ });
  await userEvent.keyboard("jad");
  expect(calls.some((c) => c.method === "POST")).toBe(false);
});

test("a question arriving live shows up in Needs you", async () => {
  let questions: typeof inboxData.questions = [];
  mockApi({
    "GET /api/overview": () => json(inboxOverview),
    "GET /api/inbox": () => json({ questions, runs: [] }),
  });
  renderPage(<Overview />);
  await screen.findByText("Nothing waits on you.");
  questions = inboxData.questions.slice(0, 1);
  act(() =>
    latestSource().emit(
      event({ id: 40, subject_type: "question", subject_id: "q_p", kind: "question.created", data: {} }),
    ),
  );
  expect(await screen.findByRole("link", { name: /Claude wants to push/ })).toBeInTheDocument();
});

// M4 Task 19. Failure modes: a workflow question (no run) shows no task; a
// plan gate lands under Failures; delivered PRs are missing or link
// somewhere other than the PR; an older inbox payload without `delivered`
// crashes the page.
test("workflow questions name their task; delivered PRs have their own section", async () => {
  mockApi({
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () =>
      json({
        questions: [
          question({
            id: "q_gate",
            run_id: null,
            kind: "approval",
            workflow_id: "wf_1",
            task_id: "t_1",
            task_title: "Add health",
            body: { gate: "plan", title: "Approve the plan", actions: ["approve"] },
          }),
          question({
            id: "q_cap",
            run_id: null,
            kind: "failure",
            workflow_id: "wf_2",
            task_id: "t_2",
            task_title: "Add metrics",
            body: { error_kind: "cycle_cap", actions: ["manual"] },
          }),
        ],
        runs: [],
        delivered: [
          {
            task_id: "t_3",
            title: "Add logging",
            workflow_id: "wf_3",
            delivered_at: "2026-10-01T12:00:00+00:00",
            pr: { number: 7, url: "https://github.com/octo/app/pull/7", draft: true, not_approved: true, adopted: false, head_sha: "c".repeat(40) },
          },
        ],
      }),
  });
  renderPage(<Overview />);
  const needs = await screen.findByRole("region", { name: "Needs you" });
  expect(await within(needs).findByText(/Add health/)).toBeInTheDocument();
  const failures = screen.getByRole("region", { name: "Failures" });
  expect(within(failures).getByText(/Add metrics/)).toBeInTheDocument();
  const delivered = screen.getByRole("region", { name: "Delivered" });
  const pr = within(delivered).getByRole("link", { name: "PR #7" });
  expect(pr).toHaveAttribute("href", "https://github.com/octo/app/pull/7");
  expect(pr).toHaveAttribute("rel", "noreferrer noopener");
  expect(within(delivered).getByRole("link", { name: "Add logging" })).toHaveAttribute("href", "/tasks/t_3");
  expect(delivered).toHaveTextContent("draft, not approved");
});

// M4 final product: the inbox's PR link is https only.
test("a delivered PR with a non-https url is text, not a link", async () => {
  mockApi({
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () =>
      json({
        questions: [],
        runs: [],
        delivered: [
          {
            task_id: "t_3",
            title: "Add logging",
            workflow_id: "wf_3",
            delivered_at: "2026-10-01T12:00:00+00:00",
            pr: { number: 7, url: "javascript:alert(1)", draft: false, not_approved: false, adopted: false, head_sha: "c".repeat(40) },
          },
        ],
      }),
  });
  renderPage(<Overview />);
  const delivered = await screen.findByRole("region", { name: "Delivered" });
  expect(await within(delivered).findByText("PR #7")).toBeInTheDocument();
  expect(within(delivered).queryByRole("link", { name: "PR #7" })).toBeNull();
});

test("an inbox without delivered entries says so", async () => {
  mockApi({
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
  });
  renderPage(<Overview />);
  const delivered = await screen.findByRole("region", { name: "Delivered" });
  expect(await within(delivered).findByText("No pull requests yet.")).toBeInTheDocument();
});

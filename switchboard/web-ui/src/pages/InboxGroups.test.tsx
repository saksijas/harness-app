import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { activeRun, event, overview, question, task } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Questions } from "./Questions"; // repolish Task 5: the inbox groups moved to /inbox (Ruling C13)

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
  renderPage(<Questions />);
  const needs = await screen.findByRole("region", { name: "Needs you" });
  const link = await within(needs).findByRole("link", { name: /Claude wants to push/ });
  expect(link).toHaveAttribute("href", "/questions/q_p");
  expect(needs).toHaveTextContent("Needs a push");

  const ready = screen.getByRole("region", { name: "Ready to inspect" });
  expect(within(ready).getByRole("link", { name: "Finished docs" })).toHaveAttribute("href", "/runs/r_i");
  expect(ready).not.toHaveTextContent("Still going");

  const failures = screen.getByRole("region", { name: "Stuck" });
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

});

test("empty groups say so", async () => {
  mockApi({
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
  });
  renderPage(<Questions />);
  expect(await screen.findByText("Nothing waits on you.")).toBeInTheDocument();
  expect(screen.getByText("Nothing to inspect.")).toBeInTheDocument();
  expect(screen.getByText("Nothing is stuck.")).toBeInTheDocument();
});

// With no card selected a and d do nothing (j would select a card, which is the Questions page's job).
test("the inbox never answers: a and d send nothing", async () => {
  const calls = mockApi({
    "GET /api/overview": () => json(inboxOverview),
    "GET /api/inbox": () => json(inboxData),
  });
  renderPage(<Questions />);
  await screen.findByRole("link", { name: /Claude wants to push/ });
  await userEvent.keyboard("ad");
  expect(calls.some((c) => c.method === "POST")).toBe(false);
});

test("a question arriving live shows up in Needs you", async () => {
  let questions: typeof inboxData.questions = [];
  mockApi({
    "GET /api/overview": () => json(inboxOverview),
    "GET /api/inbox": () => json({ questions, runs: [] }),
  });
  renderPage(<Questions />);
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
  renderPage(<Questions />);
  const needs = await screen.findByRole("region", { name: "Needs you" });
  expect(await within(needs).findByText(/Add health/)).toBeInTheDocument();
  const failures = screen.getByRole("region", { name: "Stuck" });
  expect(within(failures).getByText(/Add metrics/)).toBeInTheDocument();
  const delivered = screen.getByRole("region", { name: "Ready to review" });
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
  renderPage(<Questions />);
  const delivered = await screen.findByRole("region", { name: "Ready to review" });
  expect(await within(delivered).findByText("PR #7")).toBeInTheDocument();
  expect(within(delivered).queryByRole("link", { name: "PR #7" })).toBeNull();
});

test("an inbox without delivered entries says so", async () => {
  mockApi({
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
  });
  renderPage(<Questions />);
  const delivered = await screen.findByRole("region", { name: "Ready to review" });
  expect(await within(delivered).findByText("No pull requests yet.")).toBeInTheDocument();
});

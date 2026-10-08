/*
 * M4b Task 16: where the rest of the dashboard meets stack reviews (its own
 * file: the M4L fix round edits Overview/TaskDetail/NewTask tests).
 * Failure modes, written first:
 * 1. A completed stack review never reaches the inbox, or its row links
 *    somewhere other than the review page; an older inbox payload without
 *    `stack_reviews` crashes the inbox.
 * 2. A stack task's page shows no way to the review, offers Queue on its
 *    draft (the workflow owns it), or draws a delivery timeline.
 * 3. New task's Review stack mode still asks for a title and body (a manual
 *    task) instead of the stack request.
 * 4. A live stack_review event refreshes nothing.
 * 5. The stack gate's labels differ from Telegram's (one shared table).
 */
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import actionLabels from "../../../src/switchboard/channels/action_labels.json";
import { keys, stackKeys } from "../api/queries";
import { questionLabel } from "../components/QuestionCard";
import { event, overview, persona, question, task } from "../test/fixtures";
import { stackReviewItem, stackSummary } from "../test/stackFixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { keysFor } from "../live/LiveEvents";
import { NewTask } from "./NewTask";
import { Inbox } from "../components/Inbox"; // repolish Task 5: Agents no longer mounts it
import { TaskDetail } from "./TaskDetail";

test("Ready to inspect lists completed stack reviews linking to their page", async () => {
  mockApi({
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () =>
      json({
        questions: [],
        runs: [],
        delivered: [],
        stack_reviews: [
          stackReviewItem(),
          stackReviewItem({
            id: "sr_2",
            numbers: [7],
            latest: stackSummary({ id: "ss_000000000009", freshness: "stale" }),
          }),
        ],
      }),
  });
  renderPage(<Inbox overview={overview()} />);
  const ready = await screen.findByRole("region", { name: "Ready to inspect" });
  const link = await within(ready).findByRole("link", { name: "Stack review: octo/app #11 → #12 → #13" });
  expect(link).toHaveAttribute("href", "/stack-reviews/sr_1");
  expect(link.closest("li")).toHaveTextContent("2 findings (1 critical)");
  const stale = within(ready).getByRole("link", { name: "Stack review: octo/app #7" });
  expect(stale.closest("li")).toHaveTextContent("stale");
  expect(within(ready).queryByText("Nothing to inspect.")).toBeNull();
});

test("an older inbox payload without stack_reviews still renders", async () => {
  mockApi({
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
  });
  renderPage(<Inbox overview={overview()} />);
  const ready = await screen.findByRole("region", { name: "Ready to inspect" });
  expect(within(ready).getByText("Nothing to inspect.")).toBeInTheDocument();
});

test("a stack task links its review, has no delivery timeline and no Queue", async () => {
  mockApi({
    "GET /api/tasks/t_stack": () =>
      json({
        ...task({ id: "t_stack", status: "draft", mode: "review_stack", title: "Stack review: octo/app #11, #12" }),
        runs: [],
        events: [],
        delivery: null,
        stack_review_id: "sr_1",
      }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_stack", route: "/tasks/:taskId" });
  expect(await screen.findByRole("link", { name: "Open stack review" })).toHaveAttribute(
    "href",
    "/stack-reviews/sr_1",
  );
  expect(screen.queryByRole("button", { name: "Queue" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Start delivery" })).toBeNull();
});

test("New task: Review stack shows the stack request instead of title and body", async () => {
  mockApi({
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main", roles: {}, allow_mcp: false }]),
    "GET /api/personas": () => json([persona({ id: "p_stack", name: "Stack Reviewer", role: "review_stack" })]),
  });
  renderPage(<NewTask />, { path: "/tasks/new", route: "/tasks/new" });
  await screen.findByRole("option", { name: "app (main)" });
  await userEvent.selectOptions(screen.getByLabelText("Mode"), "review_stack");
  expect(screen.getByText(/Read-only: nothing is posted to GitHub\./)).toBeInTheDocument();
  expect(screen.getByLabelText("Pull request links, bottom of the stack first")).toBeInTheDocument();
  expect(screen.queryByLabelText("Title")).toBeNull();
  expect(screen.queryByLabelText("What should the agent do?")).toBeNull();
  expect(screen.queryByRole("button", { name: "Start now" })).toBeNull();
  expect(screen.getByRole("button", { name: "Review" })).toBeInTheDocument();
  // Back to Code: the task form returns.
  await userEvent.selectOptions(screen.getByLabelText("Mode"), "code");
  expect(screen.getByLabelText("Title")).toBeInTheDocument();
});

test("a stack_review event refreshes stack views and the inbox", () => {
  expect(
    keysFor(event({ subject_type: "stack_review", subject_id: "sr_1", kind: "stack.freshness", data: {} })),
  ).toEqual([stackKeys.all, keys.inbox]);
});

test("the stack gate uses the shared action labels and has a title", () => {
  expect(actionLabels.allow).toBe("Allow these changes");
  expect(actionLabels.cancel).toBe("Cancel delivery");
  expect(
    questionLabel(
      question({ run_id: null, workflow_id: "wf_s", kind: "approval", body: { gate: "stack_config" } }),
    ),
  ).toBe("Agent configuration in the stack"); // M4S final fix E (deliberate change: the stack gate holds agent configuration only)
});

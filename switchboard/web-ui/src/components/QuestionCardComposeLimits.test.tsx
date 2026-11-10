/*
 * A composed task's limit questions (compose/questions.py raise_cap_tx,
 * raise_idle_tx, raise_budget_tx) and any compose kind the dashboard does not
 * know yet. Failure modes:
 * 1. The card is blank: a bare "Approval" title, no sentence, no buttons
 *    (the live idle question q_acbb3a7e4b06, the bug this file pins).
 * 2. A row raised before the server sent `summary_plain` says nothing.
 * 3. A button is missing for one of `body.actions`, or an answer is not
 *    exactly {action} (compose.questions.validate refuses extra keys).
 * 4. Stop (it cancels the task) goes without a confirmation.
 * 5. The budget question keeps a manual run's words ("the worktree is kept")
 *    or its Allow/Deny, Retry or Take over.
 * 6. An unknown compose kind renders nothing.
 * 7. The chat card's one row has no preview, or cannot answer in one tap.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import type { Question } from "../api/types";
import { question } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { ChatQuestionCard, QuestionCard, questionLabel } from "./QuestionCard";

const WF = { run_id: null, workflow_id: "wf_1", task_id: "t_9", task_title: "Login page" };
const ANSWER = "POST /api/questions/q_acbb3a7e4b06/answer";

const IDLE_SENTENCE = "Every agent on Login page is idle and nothing is waiting. Resume the task or stop it?";
const idle = (body: Record<string, unknown> = {}): Question =>
  question({
    ...WF,
    id: "q_acbb3a7e4b06",
    kind: "approval",
    body: { compose: "idle", actions: ["resume", "stop"], task_id: "t_9", task_title: "Login page", summary_plain: IDLE_SENTENCE, ...body },
  });
const OLD_IDLE = (): Question =>
  question({ ...WF, id: "q_acbb3a7e4b06", kind: "approval", body: { compose: "idle", actions: ["resume", "stop"] } });

const CAP_SENTENCE = "Login page used 41 of its 40 orchestrator turns. Extend the turn limit or stop the task?";
const cap = (body: Record<string, unknown> = {}): Question =>
  question({
    ...WF,
    id: "q_acbb3a7e4b06",
    kind: "approval",
    body: { compose: "cap", turns: 41, turn_cap: 40, actions: ["extend", "stop"], summary_plain: CAP_SENTENCE, ...body },
  });

const BUDGET_SENTENCE = "Login page spent $1.20 of its $1.00 cost cap. Raise the cap or drop the task?";
const budget = (body: Record<string, unknown> = {}): Question =>
  question({
    ...WF,
    id: "q_acbb3a7e4b06",
    kind: "failure",
    body: {
      compose: "budget",
      error_kind: "budget",
      actions: ["extend", "stop"],
      cap: { kind: "cost_usd", used: 1.2, cap: 1.0 },
      reached: "run",
      extend: { kind: "cost_usd", amount: 0.5, percent: 50 },
      top_runs: [],
      budget: {},
      cost_note: null,
      detail: "The task reached its cost cap ($1.20 of $1.00), so no new agent or message starts until you answer; the agents in flight keep running.",
      summary_plain: BUDGET_SENTENCE,
      ...body,
    },
  });

const shrink = (): Question =>
  question({
    ...WF,
    id: "q_acbb3a7e4b06",
    kind: "approval",
    body: { compose: "shrink", actions: ["go_ahead", "stop"], reason: "too big", files: 12 },
  });

const posts = (calls: { method: string; body: unknown }[]) => calls.filter((c) => c.method === "POST");

test("idle: its title, the sentence, Resume and Stop; no Allow/Deny", () => {
  renderPage(<QuestionCard question={idle()} />);
  expect(screen.getByRole("article", { name: "Task idle question" })).toBeInTheDocument();
  expect(screen.getByText(IDLE_SENTENCE)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Resume" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Allow|Deny/ })).toBeNull();
  expect(questionLabel(idle())).toBe("Task idle");
});

test("idle: Resume posts {action: resume} only", async () => {
  const calls = mockApi({ [ANSWER]: () => json(idle()) });
  renderPage(<QuestionCard question={idle()} />);
  await userEvent.click(screen.getByRole("button", { name: "Resume" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "resume" } });
});

test("idle: Stop asks first, then posts {action: stop}", async () => {
  const calls = mockApi({ [ANSWER]: () => json(idle()) });
  renderPage(<QuestionCard question={idle()} />);
  await userEvent.click(screen.getByRole("button", { name: "Stop" }));
  let dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent(/cancels the task/);
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(calls).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Stop" }));
  dialog = await screen.findByRole("alertdialog");
  await userEvent.click(within(dialog).getByRole("button", { name: "Stop" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "stop" } });
});

test("an old idle row without summary_plain still says what waits", () => {
  renderPage(<QuestionCard question={OLD_IDLE()} />);
  expect(screen.getByRole("article", { name: "Task idle question" })).toBeInTheDocument();
  expect(screen.getByText(IDLE_SENTENCE)).toBeInTheDocument(); // the task title from the question
  expect(screen.getByRole("button", { name: "Resume" })).toBeInTheDocument();
});

test("an old cap row without summary_plain says its turns and cap", () => {
  renderPage(<QuestionCard question={cap({ summary_plain: undefined })} />);
  expect(screen.getByText(CAP_SENTENCE)).toBeInTheDocument();
});

test("an old budget row without summary_plain says its detail", () => {
  renderPage(<QuestionCard question={budget({ summary_plain: undefined })} />);
  expect(screen.getByText(/reached its cost cap \(\$1\.20 of \$1\.00\)/)).toBeInTheDocument();
});

test("cap: its title, the sentence; Extend posts {action: extend}", async () => {
  const calls = mockApi({ [ANSWER]: () => json(cap()) });
  renderPage(<QuestionCard question={cap()} />);
  expect(screen.getByRole("article", { name: "Turn limit reached question" })).toBeInTheDocument();
  expect(screen.getByText(CAP_SENTENCE)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Stop" })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Extend" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "extend" } });
});

// 068 Task 4: the budget's buttons are Raise cap +<percent>% and Drop
test("budget: its title, the sentence, Raise cap and Drop only, a composed task's words", async () => {
  const calls = mockApi({ [ANSWER]: () => json(budget()) });
  renderPage(<QuestionCard question={budget()} />);
  expect(screen.getByRole("article", { name: "Budget reached question" })).toBeInTheDocument();
  expect(screen.getByText(BUDGET_SENTENCE)).toBeInTheDocument();
  const buttons = screen.getAllByRole("button").map((b) => b.textContent);
  expect(buttons).toEqual(["Raise cap +50%", "Drop"]);
  expect(screen.queryByText(/worktree is kept/)).toBeNull();
  expect(questionLabel(budget())).toBe("Budget reached");
  await userEvent.click(screen.getByRole("button", { name: "Raise cap +50%" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "extend" } });
});

test("an unknown compose kind: a title, its body as key/values, a button per action", async () => {
  const calls = mockApi({ [ANSWER]: () => json(shrink()) });
  renderPage(<QuestionCard question={shrink()} />);
  const card = screen.getByRole("article", { name: "Task question (shrink) question" });
  expect(within(card).getByText("reason")).toBeInTheDocument();
  expect(within(card).getByText("too big")).toBeInTheDocument();
  expect(within(card).getByText("files")).toBeInTheDocument();
  expect(within(card).getByText("12")).toBeInTheDocument();
  expect(within(card).queryByText("actions")).toBeNull();
  expect(questionLabel(shrink())).toBe("Task question (shrink)");
  await userEvent.click(screen.getByRole("button", { name: "Go ahead" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "go_ahead" } });
});

test("chat card, idle: the sentence and Resume in one tap", async () => {
  const calls = mockApi({ [ANSWER]: () => json(idle()) });
  renderPage(<ChatQuestionCard question={idle()} />);
  expect(screen.getByText("Task idle")).toBeInTheDocument();
  expect(screen.getByText(IDLE_SENTENCE)).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /More|Answer/ })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Resume" }));
  await waitFor(() => expect(posts(calls)).toHaveLength(1));
  expect(posts(calls)[0]?.body).toEqual({ answer: { action: "resume" } });
});

test("chat card, budget: Raise cap (its percent) and Drop with a composed task's words", () => {
  mockApi({});
  renderPage(<ChatQuestionCard question={budget({ extend: { kind: "cost_usd", amount: 0.25, percent: 25 } })} />);
  expect(screen.getByText("Budget reached")).toBeInTheDocument();
  expect(screen.getByText(BUDGET_SENTENCE)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Raise cap +25%" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Drop" })).toBeInTheDocument();
  expect(screen.queryByText(/worktree is kept/)).toBeNull();
});

test("chat card, unknown kind: its key/values and its actions", () => {
  mockApi({});
  renderPage(<ChatQuestionCard question={shrink()} />);
  expect(screen.getByText("Task question (shrink)")).toBeInTheDocument();
  expect(screen.getByText("too big")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Go ahead" })).toBeInTheDocument();
});

test("compact chat rows: the sentence (or the old row's) is the preview", () => {
  mockApi({});
  renderPage(
    <>
      <ChatQuestionCard question={OLD_IDLE()} compact />
      <ChatQuestionCard question={{ ...cap(), id: "q_2" }} compact />
    </>,
  );
  expect(screen.getByText(`· ${IDLE_SENTENCE}`)).toBeInTheDocument();
  expect(screen.getByText(`· ${CAP_SENTENCE}`)).toBeInTheDocument();
});

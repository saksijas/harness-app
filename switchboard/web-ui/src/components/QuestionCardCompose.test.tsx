/*
 * A composed task's questions (compose/questions.py): kind `approval`,
 * `body.compose` set ("ask", "plan") and no `body.gate`. Failure modes:
 * 1. The card is empty: only a bare "Approval" title, no question text, no
 *    options, no plan summary (the bug this file pins).
 * 2. A compose question gets Allow/Deny ({allow}), which validate rejects.
 * 3. Answers in a shape compose.questions.validate rejects: an ask answer
 *    without action "answer", with both or neither of `choice` and `text`, a
 *    choice not among the options, empty text; a plan answer with extra
 *    fields, or a comment without text.
 * 4. Stop (it cancels the task) goes without a confirmation.
 * 5. The chat card offers a one-tap answer that needs typing (a comment).
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { question } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { ChatQuestionCard, QuestionCard, questionLabel } from "./QuestionCard";

const WF = { run_id: null, workflow_id: "wf_1", task_id: "t_db64dfa7bec8", task_title: "Questions first" };

const ASK_TEXT =
  "1ALL-3419 Phase 0 is done. Should the builder go ahead with Phase 1 while you run those?";
const OPTIONS = [
  "Defaults; go on to Phase 1; I'll run the staging steps",
  "Defaults, but wait for the staging results first",
  "I'll pick the alternatives myself (reply in words)",
  "Stop here",
];
const ask = () =>
  question({
    ...WF,
    id: "q_788af14a49ab",
    kind: "approval",
    body: { actions: ["answer"], compose: "ask", open_point: "n_699a9890b50c", options: OPTIONS, question: ASK_TEXT },
  });

const PLAN_REF = "t_db64dfa7bec8:docs/superpowers/specs/2026-10-28-questions-to-orchestrator-first.md";
const plan = () =>
  question({
    ...WF,
    id: "q_01d356df4619",
    kind: "approval",
    body: {
      actions: ["approve", "comment", "stop"],
      compose: "plan",
      plan_blob: "ad11777b0000",
      plan_commit: "5c014124abcdef0123",
      plan_ref: PLAN_REF,
      summary_plain: "Questions go to the orchestrator first",
    },
  });

const ASK_ANSWER = "POST /api/questions/q_788af14a49ab/answer";
const PLAN_ANSWER = "POST /api/questions/q_01d356df4619/answer";

test("compose ask: the question, one button per option, no Allow/Deny", () => {
  renderPage(<QuestionCard question={ask()} />);
  expect(screen.getByRole("article", { name: "Question from the orchestrator question" })).toBeInTheDocument();
  expect(screen.getByText(ASK_TEXT)).toBeInTheDocument();
  for (const o of OPTIONS) expect(screen.getByRole("button", { name: o })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Allow|Deny|Approve/ })).toBeNull();
  expect(questionLabel(ask())).toBe("Question from the orchestrator");
});

test("compose ask: an option posts {action: answer, choice}", async () => {
  const calls = mockApi({ [ASK_ANSWER]: () => json(ask()) });
  renderPage(<QuestionCard question={ask()} />);
  await userEvent.click(screen.getByRole("button", { name: OPTIONS[1] }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "answer", choice: OPTIONS[1] } });
});

test("compose ask: a free-text reply posts {action: answer, text}, never empty", async () => {
  const calls = mockApi({ [ASK_ANSWER]: () => json(ask()) });
  renderPage(<QuestionCard question={ask()} />);
  const send = screen.getByRole("button", { name: "Send reply" });
  expect(send).toBeDisabled();
  await userEvent.type(screen.getByRole("textbox", { name: "Your reply" }), "   ");
  expect(send).toBeDisabled();
  await userEvent.type(screen.getByRole("textbox", { name: "Your reply" }), " Use option B for staging ");
  await userEvent.click(send);
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "answer", text: "Use option B for staging" } });
});

test("compose plan: the title, summary, plan file and commit, and its three actions", () => {
  renderPage(<QuestionCard question={plan()} />);
  expect(screen.getByRole("article", { name: "Plan approval question" })).toBeInTheDocument();
  expect(screen.getByText("Questions go to the orchestrator first")).toBeInTheDocument();
  expect(
    screen.getByText("docs/superpowers/specs/2026-10-28-questions-to-orchestrator-first.md"),
  ).toBeInTheDocument();
  expect(screen.getByText("5c014124abcd")).toBeInTheDocument();
  // plan view: the whole plan is a tap away, above the actions
  expect(screen.getByRole("link", { name: "Read the whole plan" })).toHaveAttribute(
    "href",
    "/tasks/t_db64dfa7bec8/plan",
  );
  for (const name of ["Approve", "Comment", "Stop"]) {
    expect(screen.getByRole("button", { name })).toBeInTheDocument();
  }
  expect(screen.queryByRole("button", { name: /Allow|Deny/ })).toBeNull();
  expect(questionLabel(plan())).toBe("Plan approval");
});

test("compose plan: Approve posts {action: approve} only", async () => {
  const calls = mockApi({ [PLAN_ANSWER]: () => json(plan()) });
  renderPage(<QuestionCard question={plan()} />);
  await userEvent.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "approve" } });
});

test("compose plan: Comment needs text and posts {action: comment, text}", async () => {
  const calls = mockApi({ [PLAN_ANSWER]: () => json(plan()) });
  renderPage(<QuestionCard question={plan()} />);
  const comment = screen.getByRole("button", { name: "Comment" });
  expect(comment).toBeDisabled();
  await userEvent.type(screen.getByRole("textbox", { name: "Comment on the plan" }), " Split Phase 1 ");
  await userEvent.click(comment);
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "comment", text: "Split Phase 1" } });
});

test("compose plan: Stop asks first, then posts {action: stop}", async () => {
  const calls = mockApi({ [PLAN_ANSWER]: () => json(plan()) });
  renderPage(<QuestionCard question={plan()} />);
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

test("chat card, compose ask: the question and its options; a choice posts the same shape", async () => {
  const calls = mockApi({ [ASK_ANSWER]: () => json(ask()) });
  renderPage(<ChatQuestionCard question={ask()} />);
  expect(screen.getByText("Question from the orchestrator")).toBeInTheDocument();
  expect(screen.getByText(ASK_TEXT)).toBeInTheDocument();
  // four options plus a free-text reply: two in one tap, the rest on its page
  expect(screen.getByRole("link", { name: "More…" })).toHaveAttribute("href", "/questions/q_788af14a49ab");
  await userEvent.click(screen.getByRole("button", { name: OPTIONS[0] }));
  const posts = () => calls.filter((c) => c.method === "POST"); // the card reads its task too
  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(posts()[0]?.body).toEqual({ answer: { action: "answer", choice: OPTIONS[0] } });
});

test("chat card, compose plan: summary and plan file; Approve in one tap, Comment on its page", async () => {
  const calls = mockApi({ [PLAN_ANSWER]: () => json(plan()) });
  renderPage(<ChatQuestionCard question={plan()} />);
  expect(screen.getByText("Plan approval")).toBeInTheDocument();
  expect(screen.getByText("Questions go to the orchestrator first")).toBeInTheDocument();
  expect(
    screen.getByText("docs/superpowers/specs/2026-10-28-questions-to-orchestrator-first.md"),
  ).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Comment" })).toBeNull();
  // plan view
  expect(screen.getByRole("link", { name: "Read the whole plan" })).toHaveAttribute(
    "href",
    "/tasks/t_db64dfa7bec8/plan",
  );
  expect(screen.getByRole("link", { name: "More…" })).toHaveAttribute("href", "/questions/q_01d356df4619");
  await userEvent.click(screen.getByRole("button", { name: "Approve" }));
  const posts = () => calls.filter((c) => c.method === "POST"); // the card reads its task too
  await waitFor(() => expect(posts()).toHaveLength(1));
  expect(posts()[0]?.body).toEqual({ answer: { action: "approve" } });
});

test("compact chat row: the ask's question and the plan's summary are the preview", () => {
  renderPage(
    <>
      <ChatQuestionCard question={ask()} compact />
      <ChatQuestionCard question={plan()} compact />
    </>,
  );
  expect(screen.getByText(`· ${ASK_TEXT}`)).toBeInTheDocument();
  expect(screen.getByText("· Questions go to the orchestrator first")).toBeInTheDocument();
});

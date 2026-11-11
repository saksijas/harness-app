/*
 * 075c: a composed task's ask with a deadline (workflow/deadlines.py).
 * Failure modes:
 * 1. The card hides the deadline or the default, so the operator does not
 *    know Core may answer for them.
 * 2. A question Core auto-answered reads "Answered by core via deadline" with
 *    no way to change it.
 * 3. The correction posts a shape compose.questions.validate rejects.
 */
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { question } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { QuestionCard, deadlineLeft } from "./QuestionCard";

const NOW = Date.parse("2026-11-11T10:00:00Z");
const KEEP = "Keep the old label";
const USE = "Use the new label";
const OPTIONS = [KEEP, USE];
const ANSWER = "POST /api/questions/q_dl/answer";

const ask = (over: Record<string, unknown> = {}, q: Record<string, unknown> = {}) =>
  question({
    run_id: null,
    workflow_id: "wf_1",
    task_id: "t_1",
    task_title: "Button label",
    id: "q_dl",
    kind: "approval",
    body: {
      actions: ["answer"],
      compose: "ask",
      question: "Which label should the button show?",
      options: OPTIONS,
      deadline_minutes: 30,
      deadline_at: "2026-11-11T10:12:00+00:00",
      default_answer: USE,
      risk: "low",
      ...over,
    },
    ...q,
  });

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});

afterEach(() => {
  vi.useRealTimers();
});

test("deadlineLeft: minutes, hours and passed", () => {
  expect(deadlineLeft("2026-11-11T10:12:00+00:00", NOW)).toBe("Deadline in 12 min");
  expect(deadlineLeft("2026-11-11T11:30:00+00:00", NOW)).toBe("Deadline in 1 h 30 min");
  expect(deadlineLeft("2026-11-11T12:00:00+00:00", NOW)).toBe("Deadline in 2 h");
  expect(deadlineLeft("2026-11-11T09:59:00+00:00", NOW)).toBe("Deadline passed");
  expect(deadlineLeft("not a date", NOW)).toBe("");
});

test("a pending ask shows its countdown and default", () => {
  renderPage(<QuestionCard question={ask({}, { auto_answer_eligible: true })} />);
  expect(screen.getByText(/Deadline in 12 min/)).toBeInTheDocument();
  expect(screen.getByText(USE, { selector: "strong" })).toBeInTheDocument();
  expect(screen.getByText(/low risk: Core may answer with it/)).toBeInTheDocument();
});

test("a low label the server finds ineligible gets no auto-answer note", () => {
  renderPage(<QuestionCard question={ask({ risk: "low" }, { auto_answer_eligible: false })} />);
  expect(screen.getByText(/Deadline in 12 min/)).toBeInTheDocument();
  expect(screen.getByText(USE, { selector: "strong" })).toBeInTheDocument();
  expect(screen.queryByText(/Core may answer/)).toBeNull();
});

test("a normal-risk default is shown without the auto-answer note", () => {
  renderPage(<QuestionCard question={ask({ risk: "normal" })} />);
  expect(screen.getByText(/Deadline in 12 min/)).toBeInTheDocument();
  expect(screen.queryByText(/Core may answer/)).toBeNull();
});

test("an ask without a deadline shows no countdown", () => {
  renderPage(<QuestionCard question={ask({ deadline_at: undefined, default_answer: undefined })} />);
  expect(screen.queryByText(/Deadline/)).toBeNull();
});

test("Core's auto-answer says so and takes a correction", async () => {
  const answered = ask(
    {},
    {
      status: "answered",
      answer: { action: "answer", choice: USE },
      answered_by: "core",
      answered_via: "deadline",
      answered_at: "2026-11-11T10:12:00+00:00",
    },
  );
  const calls = mockApi({ [ANSWER]: () => json(answered) });
  renderPage(<QuestionCard question={answered} />);
  expect(
    screen.getByText(`Core auto-answered with “${USE}” (deadline passed). Reply to change it.`),
  ).toBeInTheDocument();
  expect(screen.queryByText(/Answered by core via deadline/)).toBeNull();
  expect(screen.queryByText(/Deadline in/)).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: KEEP }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { action: "answer", choice: KEEP } });
  expect(await screen.findByText("Correction sent to the task.")).toBeInTheDocument();
});

test("an ask the operator answered offers no correction", () => {
  renderPage(
    <QuestionCard
      question={ask({}, { status: "answered", answered_by: "user", answered_via: "web", answer: { action: "answer" } })}
    />,
  );
  expect(screen.getByText("Answered by user via web.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: KEEP })).toBeNull();
});

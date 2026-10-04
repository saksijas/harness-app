/*
 * Failure modes this file pins (written before QuestionCard existed):
 * 1. Agent text (a title, command or failure detail containing HTML) is
 *    rendered as HTML (XSS).
 * 2. `a`/`d` answer the wrong question: an unfocused card, a non yes/no
 *    question, or a keypress while typing in a field (the reason box).
 * 3. A question answered on Telegram first is reported as a generic error
 *    instead of who answered; the card keeps offering buttons afterwards.
 * 4. Answers in a shape RunManager.validate_answer rejects or the runtime
 *    misreads: permission/approval without a boolean `allow` (or without the
 *    `message` the M1 page and Telegram send), multi-select not joined with
 *    ", ", "other" text ignored, submit possible before every question has
 *    an answer.
 * 5. A failure question offers actions it did not list, or posts one.
 * 6. An answered or cancelled question still shows buttons.
 * 7. A 422 from the server (bad shape) is swallowed instead of shown.
 * 8. (M3c) "Retry on another account" shows its raw action name, offers an
 *    account the question did not list, appears without `other_accounts`,
 *    or posts without the chosen account; a limit's reset time is dropped.
 * 9. (Task 12 review) The disclosure does not say which group it opens
 *    (`aria-controls`), or points at an id that is not on the page, or two
 *    cards share the id.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { question } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { QuestionCard } from "./QuestionCard";

const ANSWER = "POST /api/questions/q_1/answer";
const DENIED = "Denied by the operator.";

test("agent text is shown as text, never as HTML", () => {
  const evil = "<img src=x onerror=alert(1)>";
  renderPage(
    <QuestionCard
      question={question({ body: { tool: "Bash", input: { command: evil }, title: evil } })}
    />,
  );
  expect(screen.getAllByText(evil, { exact: false }).length).toBeGreaterThan(0);
  expect(document.querySelector("img")).toBeNull();
  expect(document.querySelector("pre")).toHaveTextContent(`"command": "${evil}"`);
});

test("failure detail with HTML is text", () => {
  const evil = "<b>boom</b><script>alert(1)</script>";
  renderPage(
    <QuestionCard
      question={question({ kind: "failure", body: { error_kind: evil, detail: evil, actions: [] } })}
    />,
  );
  expect(screen.getAllByText(evil, { exact: false }).length).toBe(2);
  expect(document.querySelector("b, script")).toBeNull();
});

test("permission: buttons and a/d shortcuts on the focused card", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  renderPage(<QuestionCard question={question()} focused />);
  expect(screen.getByText("Claude wants to push")).toBeInTheDocument();
  expect(screen.getByText("Bash")).toBeInTheDocument();
  await userEvent.keyboard("a");
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]).toMatchObject({
    method: "POST",
    path: "/api/questions/q_1/answer",
    body: { answer: { allow: true, message: "" } },
  });
});

test("permission: d and the Deny button deny the focused card", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  const first = renderPage(<QuestionCard question={question()} focused />);
  await userEvent.keyboard("d");
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { allow: false, message: DENIED } });
  first.unmount();
  renderPage(<QuestionCard question={question()} />);
  await userEvent.click(screen.getByRole("button", { name: /Deny/ }));
  await waitFor(() => expect(calls).toHaveLength(2));
  expect(calls[1]?.body).toEqual({ answer: { allow: false, message: DENIED } });
});

test("the optional reason goes with the answer and typing it fires no shortcut", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  renderPage(<QuestionCard question={question({ kind: "approval" })} focused />);
  await userEvent.type(screen.getByLabelText("Reason (optional)"), "not on main, a d");
  expect(calls).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: /Deny/ }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({ answer: { allow: false, message: "not on main, a d" } });
});

test("shortcuts do nothing on an unfocused card or while typing", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  renderPage(
    <>
      <QuestionCard question={question()} />
      <input aria-label="elsewhere" />
    </>,
  );
  await userEvent.keyboard("a");
  await userEvent.type(screen.getByLabelText("elsewhere"), "ad");
  expect(calls).toHaveLength(0);
});

test("shortcuts do nothing on a focused decision or failure card", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  renderPage(
    <QuestionCard
      question={question({
        kind: "failure",
        body: { error_kind: "crash", detail: "boom", actions: ["retry"] },
      })}
      focused
    />,
  );
  await userEvent.keyboard("ad");
  expect(calls).toHaveLength(0);
});

test("an answer from another channel first is reported", async () => {
  mockApi({
    [ANSWER]: () =>
      json({ detail: { answered_by: "user", answered_via: "telegram", status: "answered" } }, 409),
  });
  renderPage(<QuestionCard question={question()} />);
  await userEvent.click(screen.getByRole("button", { name: /Allow/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Already answered by user via telegram.",
  );
});

test("a validation error (422) is shown inline", async () => {
  mockApi({ [ANSWER]: () => json({ detail: "action must be one of ['retry']" }, 422) });
  renderPage(
    <QuestionCard
      question={question({ kind: "failure", body: { error_kind: "crash", actions: ["retry"] } })}
    />,
  );
  await userEvent.click(screen.getByRole("button", { name: "retry" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("action must be one of ['retry']");
});

test("decision: options, other text and multi-select", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  const body = {
    questions: [
      {
        question: "Which section?",
        header: "Section",
        options: [{ label: "Install" }, { label: "Usage" }],
      },
      { question: "Which files?", multiSelect: true, options: [{ label: "a.py" }, { label: "b.py" }] },
      { question: "Name?", options: [{ label: "x" }] },
    ],
  };
  renderPage(<QuestionCard question={question({ kind: "decision", body })} />);
  const submit = screen.getByRole("button", { name: "Answer" });
  expect(submit).toBeDisabled();
  await userEvent.click(screen.getByLabelText("Usage"));
  // Picked out of order: the answer lists labels in the options' order.
  await userEvent.click(screen.getByLabelText("b.py"));
  await userEvent.click(screen.getByLabelText("a.py"));
  expect(submit).toBeDisabled();
  await userEvent.type(screen.getByLabelText("Other answer to: Name?"), "Custom");
  expect(submit).toBeEnabled();
  await userEvent.click(submit);
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({
    answer: {
      answers: { "Which section?": "Usage", "Which files?": "a.py, b.py", "Name?": "Custom" },
    },
  });
});

test("decision: unticking every multi-select option makes the answer incomplete again", async () => {
  mockApi({ [ANSWER]: () => json(question()) });
  const body = {
    questions: [{ question: "Which?", multiSelect: true, options: [{ label: "a" }, { label: "b" }] }],
  };
  renderPage(<QuestionCard question={question({ kind: "decision", body })} />);
  const submit = screen.getByRole("button", { name: "Answer" });
  await userEvent.click(screen.getByLabelText("a"));
  expect(submit).toBeEnabled();
  await userEvent.click(screen.getByLabelText("a"));
  expect(submit).toBeDisabled();
  await userEvent.type(screen.getByLabelText("Other answer to: Which?"), "   ");
  expect(submit).toBeDisabled();
});

test("failure: one button per offered action", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  const body = { error_kind: "crash", detail: "boom", actions: ["retry", "requeue", "stop"] };
  renderPage(<QuestionCard question={question({ kind: "failure", body })} />);
  expect(screen.getByText("boom")).toBeInTheDocument();
  expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([
    "retry",
    "requeue",
    "stop",
  ]);
  await userEvent.click(screen.getByRole("button", { name: "requeue" }));
  await waitFor(() => expect(calls[0]?.body).toEqual({ answer: { action: "requeue" } }));
});

test("failure: only the listed actions, none when the list is missing", () => {
  renderPage(
    <QuestionCard question={question({ kind: "failure", body: { error_kind: "crash" } })} />,
  );
  expect(screen.queryByRole("button")).toBeNull();
});

test("an answered question shows who answered and offers no buttons", () => {
  renderPage(
    <QuestionCard
      question={question({ status: "answered", answered_by: "user", answered_via: "web" })}
    />,
  );
  expect(screen.getByText("Answered by user via web.")).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull();
});

test("a cancelled decision offers no form", () => {
  renderPage(
    <QuestionCard
      question={question({
        kind: "decision",
        status: "cancelled",
        body: { questions: [{ question: "Which?", options: [{ label: "a" }] }] },
      })}
    />,
  );
  expect(screen.getByText("Cancelled.")).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
});

test("a routine question is read-only", () => {
  renderPage(
    <QuestionCard question={question({ kind: "routine", body: { question: "Run the tests?" } })} />,
  );
  expect(screen.getByText("Run the tests?")).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
});

// Fix round 1.
test("no second answer after a successful one, before the refetch lands", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  renderPage(<QuestionCard question={question()} focused />);
  await userEvent.keyboard("a");
  await waitFor(() => expect(calls).toHaveLength(1));
  await waitFor(() => expect(screen.getByRole("button", { name: /Deny/ })).toBeDisabled());
  await userEvent.keyboard("d");
  await userEvent.click(screen.getByRole("button", { name: /Deny/ }));
  expect(calls).toHaveLength(1);
});

test("decision items with the same question text are kept apart", async () => {
  const body = {
    questions: [
      { question: "Same?", options: [{ label: "one" }] },
      { question: "Same?", options: [{ label: "two" }] },
    ],
  };
  const errors: unknown[] = [];
  const original = console.error;
  console.error = (...args: unknown[]) => errors.push(args);
  try {
    renderPage(<QuestionCard question={question({ kind: "decision", body })} />);
  } finally {
    console.error = original;
  }
  expect(screen.getAllByRole("group")).toHaveLength(2);
  expect(errors.filter((e) => String(e).includes("same key"))).toHaveLength(0);
});

test("a network failure says the answer was not sent", async () => {
  vi.stubGlobal("fetch", () => Promise.reject(new TypeError("Failed to fetch")));
  renderPage(<QuestionCard question={question()} />);
  await userEvent.click(screen.getByRole("button", { name: /Allow/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Network error — not sent");
  expect(screen.getByRole("alert")).not.toHaveTextContent("Failed to fetch");
});

const LIMITED = {
  error_kind: "rate_limit",
  detail: "429",
  actions: ["retry", "requeue", "stop", "retry_other_account"],
  other_accounts: ["claude-b", "claude-c", 7],
  limit: { kind: "weekly", until: "2026-10-09T09:00:00+00:00" },
};

test("failure: retry on another account lets the operator pick one of other_accounts", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  renderPage(<QuestionCard question={question({ kind: "failure", body: LIMITED })} />);
  expect(screen.getByText(/^weekly limit, resets /)).toBeInTheDocument();
  expect(screen.queryByText(/retry_other_account/)).toBeNull();
  expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([
    "retry",
    "requeue",
    "stop",
    "Retry on another account",
  ]);
  await userEvent.click(screen.getByRole("button", { name: "Retry on another account" }));
  // Only the listed (string) accounts; nothing is sent until one is picked.
  const group = screen.getByRole("group", { name: "Retry on another account" });
  expect(within(group).getAllByRole("button").map((b) => b.textContent)).toEqual([
    "claude-b",
    "claude-c",
  ]);
  expect(calls).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Retry on claude-c" }));
  await waitFor(() =>
    expect(calls[0]?.body).toEqual({ answer: { action: "retry_other_account", account: "claude-c" } }),
  );
  expect(calls).toHaveLength(1);
});

test("failure: retry on another account is hidden without other_accounts", () => {
  const body = { error_kind: "rate_limit", detail: "429", actions: ["retry", "retry_other_account"] };
  renderPage(<QuestionCard question={question({ kind: "failure", body })} />);
  expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["retry"]);
  const empty = { ...body, other_accounts: [] };
  renderPage(<QuestionCard question={question({ id: "q_2", kind: "failure", body: empty })} />);
  expect(screen.queryByRole("button", { name: "Retry on another account" })).toBeNull();
});

test("failure: account names are text and a bad limit is ignored", async () => {
  const evil = "<img src=x onerror=alert(1)>";
  const body = { ...LIMITED, other_accounts: [evil], limit: { kind: "weekly", until: "nope" } };
  renderPage(<QuestionCard question={question({ kind: "failure", body })} />);
  expect(screen.queryByText(/limit, resets/)).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Retry on another account" }));
  expect(screen.getByRole("button", { name: `Retry on ${evil}` })).toHaveTextContent(evil);
  expect(document.querySelector("img")).toBeNull();
});

test("failure: the retry disclosure controls its account group", async () => {
  renderPage(
    <>
      <QuestionCard question={question({ kind: "failure", body: LIMITED })} />
      <QuestionCard question={question({ id: "q_2", kind: "failure", body: LIMITED })} />
    </>,
  );
  const [first, second] = screen.getAllByRole("button", { name: "Retry on another account" });
  const id = first!.getAttribute("aria-controls");
  expect(id).toBeTruthy();
  expect(second!.getAttribute("aria-controls")).not.toBe(id);
  // The controlled element exists while collapsed, hidden.
  const target = document.getElementById(id!);
  expect(target).not.toBeNull();
  expect(target).not.toBeVisible();
  expect(first).toHaveAttribute("aria-expanded", "false");
  await userEvent.click(first!);
  expect(first).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByRole("group", { name: "Retry on another account" })).toBe(target);
});

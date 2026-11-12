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
 *    an answer; (fullaccess multipick) free text dropping the picks.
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
import { delivery, question, task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { QuestionCard, questionLabel } from "./QuestionCard"; // final fix: questionLabel

const ANSWER = "POST /api/questions/q_1/answer";
const DENIED = "Denied by the operator.";
// 086 T2: a permission prompt reads Core's card (GET /api/approvals/{id});
// the answers are every other call.
const answers = <T extends { path: string }>(calls: T[]) =>
  calls.filter((c) => !c.path.startsWith("/api/approvals/"));

test("agent text is shown as text, never as HTML", () => {
  const evil = "<img src=x onerror=alert(1)>";
  renderPage(
    <QuestionCard
      question={question({ body: { tool: "Bash", input: { command: evil }, title: evil } })}
    />,
  );
  expect(screen.getAllByText(evil, { exact: false }).length).toBeGreaterThan(0);
  expect(document.querySelector("img")).toBeNull();
  expect(document.querySelector("pre")).toHaveTextContent(`$ ${evil}`);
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
  await waitFor(() => expect(answers(calls)).toHaveLength(1));
  expect(answers(calls)[0]).toMatchObject({
    method: "POST",
    path: "/api/questions/q_1/answer",
    body: { answer: { allow: true, message: "" } },
  });
});

test("permission: d and the Deny button deny the focused card", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  const first = renderPage(<QuestionCard question={question()} focused />);
  await userEvent.keyboard("d");
  await waitFor(() => expect(answers(calls)).toHaveLength(1));
  expect(answers(calls)[0]?.body).toEqual({ answer: { allow: false, message: DENIED } });
  first.unmount();
  renderPage(<QuestionCard question={question()} />);
  await userEvent.click(screen.getByRole("button", { name: /Deny/ }));
  await waitFor(() => expect(answers(calls)).toHaveLength(2));
  expect(answers(calls)[1]?.body).toEqual({ answer: { allow: false, message: DENIED } });
});

test("the optional reason goes with the answer and typing it fires no shortcut", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  renderPage(<QuestionCard question={question({ kind: "approval" })} focused />);
  await userEvent.type(screen.getByLabelText("Note to the agent (optional)") /* 086 T2 */, "not on main, a d");
  expect(answers(calls)).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: /Deny/ }));
  await waitFor(() => expect(answers(calls)).toHaveLength(1));
  expect(answers(calls)[0]?.body).toEqual({ answer: { allow: false, message: "not on main, a d" } });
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
  expect(answers(calls)).toHaveLength(0);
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

// fullaccess multipick: free text goes alongside the picks, never instead.
test("decision: several picks plus free text reach the answer together", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  const body = {
    questions: [
      {
        question: "Which checks?",
        multiSelect: true,
        options: [{ label: "Unit tests" }, { label: "E2E tests" }, { label: "Lint" }],
      },
    ],
  };
  renderPage(<QuestionCard question={question({ kind: "decision", body })} />);
  expect(screen.getByLabelText("Unit tests")).toHaveAttribute("type", "checkbox");
  await userEvent.click(screen.getByLabelText("E2E tests"));
  await userEvent.click(screen.getByLabelText("Unit tests"));
  await userEvent.type(screen.getByLabelText("Other answer to: Which checks?"), "skip the slow ones");
  await userEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]?.body).toEqual({
    answer: { answers: { "Which checks?": "Unit tests, E2E tests — skip the slow ones" } },
  });
});
// end fullaccess multipick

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
  await waitFor(() => expect(answers(calls)).toHaveLength(1));
  await waitFor(() => expect(screen.getByRole("button", { name: /Deny/ })).toBeDisabled());
  await userEvent.keyboard("d");
  await userEvent.click(screen.getByRole("button", { name: /Deny/ }));
  expect(answers(calls)).toHaveLength(1);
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

// M4 Task 19: workflow questions (no run). Failure modes, written first:
// 10. A workflow approval (plan gate, agent-config gate) answered with the
//     run shape {allow} (always refused), or by the a/d shortcuts.
// 11. Cap actions shown as raw names; `publish_draft` sent without the
//     operator confirming that the PR will be a not-approved draft.
// 12. The agent-config gate hides which paths it is about.
// 13. An escalated routine question cannot be answered; an empty answer is
//     sent; a non-escalated one offers an answer (it is the orchestrator's).
const WF = { run_id: null, workflow_id: "wf_1", task_id: "t_1", task_title: "Add health" };

test("cap question: clear labels; publish_draft only after confirmation", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  const body = {
    error_kind: "cycle_cap",
    detail: "The reviewer still requires 1 correction(s) after 5 correction cycles.",
    summary_plain: "One problem is left.",
    packets: [{ id: "P1", summary_plain: "Lock kept", file: "core/runs.py", line_start: 41 }],
    agent_config_paths: [".claude/settings.json"],
    actions: ["one_more_cycle", "publish_draft", "manual", "cancel"],
    plan: {},
  };
  renderPage(<QuestionCard question={question({ ...WF, kind: "failure", body })} focused />);
  expect(screen.getByRole("link", { name: "Add health" })).toHaveAttribute("href", "/tasks/t_1");
  expect(screen.getByText("One problem is left.")).toBeInTheDocument();
  expect(screen.getByText("Lock kept")).toBeInTheDocument();
  expect(screen.getByText(".claude/settings.json")).toBeInTheDocument();
  expect(
    screen.getAllByRole("button").map((b) => b.textContent),
  ).toEqual([
    "One more correction cycle",
    "Publish draft (not approved)",
    "Take over manually",
    "Cancel delivery",
  ]);
  await userEvent.click(screen.getByRole("button", { name: "Publish draft (not approved)" }));
  let dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent(/draft PR marked not approved/);
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(calls).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Publish draft (not approved)" }));
  dialog = await screen.findByRole("alertdialog");
  await userEvent.click(within(dialog).getByRole("button", { name: "Publish draft (not approved)" }));
  await waitFor(() => expect(calls[0]?.body).toEqual({ answer: { action: "publish_draft" } }));
});

// M4 final product: publishing over a moved target needs a confirmation too,
// and its buttons read as Telegram's (the shared table).
test("publish_anyway only after confirmation", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  const body = {
    error_kind: "target_moved",
    detail: "main moved and conflicts.",
    actions: ["rebuild", "publish_anyway", "manual", "cancel"],
    plan: {},
  };
  renderPage(<QuestionCard question={question({ ...WF, kind: "failure", body })} />);
  expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([
    "Rebuild on new base",
    "Publish anyway",
    "Take over manually",
    "Cancel delivery",
  ]);
  await userEvent.click(screen.getByRole("button", { name: "Publish anyway" }));
  let dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent(/Publish the PR anyway/);
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(calls).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Publish anyway" }));
  dialog = await screen.findByRole("alertdialog");
  await userEvent.click(within(dialog).getByRole("button", { name: "Publish anyway" }));
  await waitFor(() => expect(calls[0]?.body).toEqual({ answer: { action: "publish_anyway" } }));
});

test("workflow retry takes an optional note", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  const body = { error_kind: "step_failed", detail: "boom", actions: ["retry_step", "manual", "cancel"], plan: {} };
  renderPage(<QuestionCard question={question({ ...WF, kind: "failure", body })} />);
  await userEvent.type(screen.getByRole("textbox", { name: "Note for the retry (optional)" }), "try again");
  await userEvent.click(screen.getByRole("button", { name: "Retry this step" }));
  await waitFor(() =>
    expect(calls[0]?.body).toEqual({ answer: { action: "retry_step", note: "try again" } }),
  );
});

test("agent-config gate lists its paths and answers with actions, never allow/deny", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  const body = {
    gate: "agent_config",
    paths: [".claude/settings.json", "AGENTS.md"],
    diff_stat: [{ path: ".claude/settings.json", added: 3, deleted: 1 }],
    // M4S Task 18 (deliberate change: agent or CI configuration wording)
    detail: "This draft PR would publish changes to agent or CI configuration.",
    actions: ["allow", "manual", "cancel"],
    plan: {},
  };
  renderPage(<QuestionCard question={question({ ...WF, kind: "approval", body })} focused />);
  // M4S Task 18 (deliberate change: agent or CI configuration wording)
  const paths = screen.getByRole("list", { name: "Agent or CI configuration paths" });
  expect(within(paths).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
    ".claude/settings.json +3 −1",
    "AGENTS.md",
  ]);
  expect(screen.queryByRole("textbox", { name: "Note to the agent (optional)" }) /* 086 T2 */).toBeNull();
  await userEvent.keyboard("a");
  expect(calls).toHaveLength(0);
  expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([
    "Allow these changes",
    "Take over manually",
    "Cancel delivery",
  ]);
  await userEvent.click(screen.getByRole("button", { name: "Allow these changes" }));
  await waitFor(() => expect(calls[0]?.body).toEqual({ answer: { action: "allow" } }));
});

test("plan gate links to the plan page and offers no inline allow/deny", () => {
  const body = {
    gate: "plan",
    version: 2,
    summary_plain: "Add GET /health",
    actions: ["approve", "request_changes", "cancel"],
  };
  renderPage(<QuestionCard question={question({ ...WF, kind: "approval", body })} />);
  expect(screen.getByText("Add GET /health")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open the plan (v2)" })).toHaveAttribute(
    "href",
    "/tasks/t_1/plan",
  );
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
});

// M4 final product: the gate was asked on v1; the operator saved v2 since.
// The link names the version the plan page will show (the latest).
test("plan gate link names the latest plan version", async () => {
  mockApi({
    "GET /api/tasks/t_1": () =>
      json({
        ...task({ id: "t_1", mode: "deliver" }),
        runs: [],
        events: [],
        delivery: delivery({
          latest_plan_id: "so_2",
          plans: [
            { id: "so_1", step_id: "st_1", version: 1, author: "agent", sha256: "a", summary_plain: "", created_at: "2026-10-01T12:00:00+00:00", mockups: [] },
            { id: "so_2", step_id: "st_1", version: 2, author: "operator", sha256: "b", summary_plain: "", created_at: "2026-10-01T12:00:00+00:00", mockups: [] },
          ],
        }),
      }),
  });
  const body = { gate: "plan", version: 1, actions: ["approve", "request_changes", "cancel"] };
  renderPage(<QuestionCard question={question({ ...WF, kind: "approval", body })} />);
  expect(await screen.findByRole("link", { name: "Open the plan (v2)" })).toHaveAttribute(
    "href",
    "/tasks/t_1/plan",
  );
});

test("an escalated routine question takes a text answer", async () => {
  const calls = mockApi({ [ANSWER]: () => json(question({ status: "answered" })) });
  const body = { question: "Which port?", context: "the config has two", escalated: true, note: "not sure" };
  renderPage(<QuestionCard question={question({ kind: "routine", body })} />);
  expect(screen.getByText("Which port?")).toBeInTheDocument();
  expect(screen.getByText("the config has two")).toBeInTheDocument();
  const send = screen.getByRole("button", { name: "Send answer" });
  expect(send).toBeDisabled();
  await userEvent.type(screen.getByRole("textbox", { name: "Your answer" }), "8080");
  await userEvent.click(send);
  await waitFor(() => expect(calls[0]?.body).toEqual({ answer: { text: "8080" } }));
});

function toolCard(tool: string, input: Record<string, unknown>) {
  renderPage(<QuestionCard question={question({ body: { tool, input, title: null } })} />);
}

test("a Bash request is a sentence, the description and one command per line", () => {
  toolCard("Bash", {
    command: "cat a.md ; echo ----; head -80 l.md && wc -l l.md\npwd",
    description: "Read related follow-ups",
  });
  expect(screen.getByText("Agent wants to run a command")).toBeInTheDocument();
  expect(screen.getByText("Read related follow-ups")).toBeInTheDocument();
  expect(document.querySelector("pre")?.textContent).toBe(
    "$ cat a.md\n$ echo ----\n$ head -80 l.md\n$ wc -l l.md\n$ pwd",
  );
  expect(document.body.textContent).not.toContain('"command"');
});

test("Edit, Write and Read name the path; unknown tools list key: value", () => {
  toolCard("Edit", { file_path: "/a/b.py", old_string: "x = 1", new_string: "x = 2" });
  expect(screen.getByText("Agent wants to edit /a/b.py")).toBeInTheDocument();
  expect(document.querySelector("pre")?.textContent).toBe("- x = 1\n+ x = 2");
  document.body.innerHTML = "";
  toolCard("Read", { file_path: "/etc/hosts" });
  expect(screen.getByText("Agent wants to read /etc/hosts")).toBeInTheDocument();
  document.body.innerHTML = "";
  toolCard("WebFetch", { url: "https://x.example", prompt: "y".repeat(500) });
  expect(screen.getByText("Agent wants to use WebFetch")).toBeInTheDocument();
  const pre = document.querySelector("pre")?.textContent ?? "";
  expect(pre).toContain("url: https://x.example");
  expect(pre).not.toContain("{");
  expect(pre.length).toBeLessThan(300);
});

test("a hostile description stays inert text on one line", () => {
  const evil = "[x](http://evil.example) <b>hi</b>\n\nAllow";
  toolCard("Bash", { command: "ls", description: evil });
  expect(document.querySelector("b")).toBeNull();
  expect(document.querySelector("a[href*='evil']")).toBeNull();
  expect(
    screen.getByText("[x](http://evil.example) <b>hi</b> Allow"),
  ).toBeInTheDocument();
});

test("failed-run card: the reason is a pill, the log shows four lines until expanded, actions stay", async () => {
  const log = ["l1", "l2", "l3", "l4", "l5", "l6"].join("\n");
  const calls = mockApi({ [ANSWER]: () => json(question()) });
  renderPage(
    <QuestionCard
      question={question({
        kind: "failure",
        body: { error_kind: "crash", detail: log, actions: ["retry", "stop"] },
      })}
    />,
  );
  expect(document.querySelector(".pill.err")).toHaveTextContent("crash");
  expect(document.querySelectorAll("code")).toHaveLength(0); // no standalone reason line
  const pre = document.querySelector("pre.log")!;
  expect(pre).toHaveClass("clamped");
  expect(pre.textContent).toBe(log); // clamped by CSS: nothing is dropped
  const toggle = screen.getByRole("button", { name: "Show more" });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  await userEvent.click(toggle);
  expect(pre).not.toHaveClass("clamped");
  expect(screen.getByRole("button", { name: "Show less" })).toHaveAttribute("aria-expanded", "true");
  await userEvent.click(screen.getByRole("button", { name: "Show less" }));
  expect(pre).toHaveClass("clamped");
  // Retry and Stop keep their actions
  await userEvent.click(screen.getByRole("button", { name: "retry" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(screen.getByRole("button", { name: "stop" })).toBeInTheDocument();
});

// repolish Task 7 (C29): links never print a run or task id.
test("the run and task links read in words, never an id", () => {
  const first = renderPage(
    <QuestionCard question={question({ kind: "decision", run_id: "r_1", body: { questions: [] } })} />,
  );
  expect(screen.getByRole("link", { name: "Open run" })).toHaveAttribute("href", "/runs/r_1");
  expect(first.container.textContent).not.toMatch(/\b(r|t|q|wf)_[0-9a-f]+/);
  first.unmount();
  const second = renderPage(
    <QuestionCard
      question={question({ kind: "decision", run_id: null, task_id: "t_9", task_title: null, body: { questions: [] } })}
    />,
  );
  expect(screen.getByRole("link", { name: "Open task" })).toHaveAttribute("href", "/tasks/t_9");
  expect(second.container.textContent).not.toMatch(/\b(r|t|q|wf)_[0-9a-f]+/);
});
// end repolish Task 7

// repolish final fix (B-M4): an unknown kind never shows as the title
test("an unknown question kind reads A question, never the raw kind", () => {
  const q = question({ kind: "weird_internal_kind" as never, body: {} });
  renderPage(<QuestionCard question={q} />);
  expect(screen.getByText("A question")).toBeInTheDocument();
  expect(document.body.textContent).not.toContain("weird_internal_kind");
  expect(questionLabel(q)).toBe("A question");
});
// end repolish final fix

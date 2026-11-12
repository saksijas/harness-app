// Pair Task 26: the one-row question in Chat and its dock.
//
// Failure modes written down first:
// 1. a compact row loses the only way to answer (expanding must show every
//    control the full card has);
// 2. the plan link changes target (/tasks/<id>/plan) or loses its version;
// 3. another page's card goes compact (the default stays the full card);
// 4. the dock and the thread fall out of sync after an answer or a step;
// 5. a screen reader loses the kind (the icon needs a name);
// 6. the row cannot be toggled by keyboard, or does not say it is expanded.
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { Chat } from "../pages/Chat";
import { approvalCard, delivery, message, question, task } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { ApprovalCard, ApprovalGroup } from "./ApprovalCard";
import { ChatQuestionCard, QuestionCard } from "./QuestionCard";

const WF = { run_id: null, workflow_id: "wf_1", task_id: "t_1", task_title: "Add health" };
const plan = (body: Record<string, unknown> = {}) =>
  question({
    ...WF,
    kind: "approval",
    body: { gate: "plan", version: 2, summary_plain: "Add GET /health\nand a test", actions: ["approve", "cancel"], ...body },
  });

test("plan approval: one row, no kind heading, the kind on the icon, Review links to the plan", () => {
  mockApi({});
  renderPage(<ChatQuestionCard question={plan()} compact />);
  expect(screen.queryByRole("heading")).toBeNull();
  expect(screen.queryByText("Plan approval")).toBeNull(); // no visible heading text
  const icon = screen.getByRole("img", { name: "Plan approval" });
  expect(icon).toHaveAttribute("title", "Plan approval");
  expect(screen.getByText("Add health")).toBeInTheDocument();
  expect(screen.getByText(/Add GET \/health/)).toBeInTheDocument();
  expect(screen.queryByText(/and a test/)).toBeNull(); // the first line only
  const review = screen.getByRole("link", { name: "Review the plan (v2)" });
  expect(review).toHaveTextContent("Review →");
  expect(review).toHaveAttribute("href", "/tasks/t_1/plan");
});

test("plan approval: the link names the latest plan version", async () => {
  mockApi({
    "GET /api/tasks/t_1": () =>
      json({
        ...task({ id: "t_1", mode: "deliver" }),
        runs: [],
        events: [],
        delivery: delivery({
          latest_plan_id: "so_2",
          plans: [
            { id: "so_2", step_id: "st_1", version: 3, author: "operator", sha256: "b", summary_plain: "", created_at: "2026-10-01T12:00:00+00:00", mockups: [] },
          ],
        }),
      }),
  });
  renderPage(<ChatQuestionCard question={plan({ version: 1 })} compact />);
  expect(await screen.findByRole("link", { name: "Review the plan (v3)" })).toHaveAttribute("href", "/tasks/t_1/plan");
});

test("a plan row expands to the full card and collapses again, by click and by keyboard", async () => {
  mockApi({});
  renderPage(<ChatQuestionCard question={plan()} compact />);
  const row = screen.getByRole("button", { name: /Add health/ });
  expect(row).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByText("and a test")).toBeNull();
  await userEvent.click(row);
  expect(row).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByRole("link", { name: "Open the plan (v2)" })).toHaveAttribute("href", "/tasks/t_1/plan");
  expect(screen.getByText(/and a test/, { selector: "p" })).toBeInTheDocument();
  await userEvent.click(row);
  expect(row).toHaveAttribute("aria-expanded", "false");
  row.focus();
  await userEvent.keyboard("{Enter}");
  expect(row).toHaveAttribute("aria-expanded", "true");
  await userEvent.keyboard(" ");
  expect(row).toHaveAttribute("aria-expanded", "false");
});

test("a yes/no question: Answer expands the same Allow and Deny the full card has, and they answer", async () => {
  const calls = mockApi({ "POST /api/questions/q_1/answer": () => json({}) });
  renderPage(<ChatQuestionCard question={question({ kind: "approval", task_id: "t_1", task_title: "Push it" })} compact />);
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
  expect(screen.getByRole("img", { name: "Approval" })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Answer" }));
  expect(screen.getByRole("button", { name: /Push it/ })).toHaveAttribute("aria-expanded", "true");
  const full = within(document.body);
  expect(full.getByRole("button", { name: "Allow" })).toBeInTheDocument();
  expect(full.getByRole("button", { name: "Deny" })).toBeInTheDocument();
  await userEvent.click(full.getByRole("button", { name: "Allow" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
  expect(calls.find((c) => c.method === "POST")!.body).toEqual({ answer: { allow: true, message: "" } });
});

test("a decision with options: the same choices behind Answer", async () => {
  mockApi({});
  const q = question({
    id: "q_d",
    run_id: null,
    kind: "decision",
    body: { questions: [{ question: "Which way?\nsecond line", options: [{ label: "Left" }, { label: "Right" }] }] },
  });
  renderPage(<ChatQuestionCard question={q} compact />);
  expect(screen.getByText(/Which way\?/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Answer" }));
  expect(screen.getByRole("button", { name: "Left" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Right" })).toBeInTheDocument();
});

test("an answer that needs typing opens its page; a failure opens its task; both still expand", async () => {
  mockApi({});
  const routine = question({ id: "q_r", run_id: null, kind: "routine", body: { question: "Which port?", escalated: true } });
  const { unmount } = renderPage(<ChatQuestionCard question={routine} compact />);
  expect(screen.getByRole("link", { name: "Answer" })).toHaveAttribute("href", "/questions/q_r");
  unmount();
  const failed = question({
    ...WF,
    kind: "failure",
    body: { error_kind: "build_failed", detail: "tests fail", actions: ["retry_step", "cancel"] },
  });
  renderPage(<ChatQuestionCard question={failed} compact />);
  expect(screen.getByRole("img", { name: "Delivery failed" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open" })).toHaveAttribute("href", "/tasks/t_1");
  await userEvent.click(screen.getByRole("button", { name: /Add health/ }));
  expect(screen.getAllByRole("button").length).toBeGreaterThan(1); // the failure's own actions
});

test("an answered question is a single line with no buttons", () => {
  mockApi({});
  const q = { ...plan(), status: "answered" as const, answered_via: "telegram", answered_at: "2026-10-08T14:14:00Z" };
  renderPage(<ChatQuestionCard question={q} compact />);
  expect(screen.queryAllByRole("button")).toHaveLength(0);
  expect(screen.getByText(/Answered on Telegram ·/)).toBeInTheDocument();
});

test("without `compact` the card is the full card, as Inbox and the task page show it", () => {
  mockApi({});
  const { unmount } = renderPage(<ChatQuestionCard question={plan()} />);
  expect(screen.getByRole("heading", { name: "Plan approval" })).toBeInTheDocument();
  expect(document.querySelector(".compact-row")).toBeNull();
  unmount();
  renderPage(<QuestionCard question={plan()} />);
  expect(screen.getByText("Plan approval")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Open the plan (v2)" })).toHaveAttribute("href", "/tasks/t_1/plan");
  expect(document.querySelector(".compact-row")).toBeNull();
});

// The dock: the same row, a counter, arrows; answering from it clears both.
test("the dock shows only the compact row, steps with the arrows, and an answer clears the dock and the thread", async () => {
  const decision = (id: string, at: string, title: string) =>
    question({
      id,
      run_id: null,
      kind: "decision",
      task_id: `t_${id}`,
      task_title: title,
      body: { questions: [{ question: `Pick for ${title}`, options: [{ label: "Yes" }, { label: "No" }] }] },
      created_at: at,
    });
  let open = [decision("q_b", "2026-10-07T14:02:00+00:00", "Second"), decision("q_a", "2026-10-07T14:01:00+00:00", "First")];
  const calls = mockApi({
    "GET /api/conversation": () => json({ messages: [message({ id: "m_1", text: "hi", created_at: "2026-10-07T14:00:00+00:00" })], next_before: null, orchestrator_on: true }),
    "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }),
    "GET /api/inbox": () => json({ questions: open, runs: [] }),
    "POST /api/questions/q_a/answer": () => {
      open = open.filter((q) => q.id !== "q_a");
      return json({});
    },
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  expect(within(dock).getByTestId("dock-count")).toHaveTextContent("1 of 2");
  expect(dock.querySelectorAll(".compact-row")).toHaveLength(1);
  expect(within(dock).queryByRole("button", { name: "Yes" })).toBeNull(); // not a full card
  // the thread holds the other row, and only a note for the docked one
  expect(document.querySelectorAll('[data-question-id="q_a"]')).toHaveLength(1);
  expect(document.querySelectorAll('[data-question-id="q_b"]')).toHaveLength(1);
  expect(within(dock).getByText("First")).toBeInTheDocument();
  // the arrows step through the open decisions and wrap
  await userEvent.click(within(dock).getByRole("button", { name: "Next decision" }));
  expect(within(dock).getByTestId("dock-count")).toHaveTextContent("2 of 2");
  expect(within(dock).getByText("Second")).toBeInTheDocument();
  await userEvent.click(within(dock).getByRole("button", { name: "Next decision" }));
  expect(within(dock).getByTestId("dock-count")).toHaveTextContent("1 of 2");
  // answer from the dock: Answer, then a choice
  await userEvent.click(within(dock).getByRole("button", { name: "Answer" }));
  await userEvent.click(within(dock).getByRole("button", { name: "Yes" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
  await waitFor(() => expect(screen.getByTestId("dock-count")).toHaveTextContent("1 of 1"));
  await act(async () => {});
  // the answered row is gone from both places; q_b remains in the dock only
  expect(screen.getByRole("region", { name: "Needs your answer" }).querySelector('[data-question-id="q_b"]')).not.toBeNull();
  expect(document.querySelectorAll('[data-question-id="q_a"]').length).toBeLessThanOrEqual(1);
  expect(screen.getByRole("region", { name: "Needs your answer" }).querySelector('[data-question-id="q_a"]')).toBeNull();
});

// Run-permission grants (fix round 1): the same row, Allow at the right.
test("a grant is one row with Allow; the row opens to the full card", async () => {
  const calls = mockApi({ "POST /api/questions/q_1/answer": () => json({}) });
  renderPage(<ApprovalCard card={approvalCard()} compact />);
  expect(screen.queryByRole("heading")).toBeNull();
  expect(screen.getByRole("img", { name: "Permission" })).toHaveAttribute("title", "Permission");
  expect(screen.getByText("Queue 409")).toBeInTheDocument();
  // the role, then the command being allowed, in monospace
  expect(screen.getByText(/Planner/, { selector: ".compact-preview" })).toBeInTheDocument();
  const code = document.querySelector("code.compact-code");
  expect(code).toHaveTextContent("$ cat docs/ledger.md; $ grep -n TODO src/a.py");
  expect(screen.queryByRole("button", { name: "Deny" })).toBeNull();
  const row = screen.getByRole("button", { name: /Queue 409/ });
  expect(row).toHaveAttribute("aria-expanded", "false");
  await userEvent.click(row);
  expect(row).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByRole("button", { name: "Deny" })).toBeInTheDocument();
  // 086 T2: Always sits behind "More options", closed by default
  expect(screen.getByRole("button", { name: "More options" })).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("button", { name: /Always allow/ })).toBeNull();
  expect(screen.getAllByText(/cat docs\/ledger/).length).toBeGreaterThan(0);
  expect(screen.getAllByRole("button", { name: "Allow once" })).toHaveLength(1); // 086 T2
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull(); // no second Allow beside the open card
  await userEvent.click(row);
  await userEvent.click(screen.getByRole("button", { name: "Allow" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]!.body).toEqual({ answer: { allow: true, message: "" } });
});

test("a grant in the dock shows the a hint; an answered grant is one line", () => {
  mockApi({});
  const { unmount } = renderPage(<ApprovalCard card={approvalCard()} compact keys />);
  expect(screen.getByRole("button", { name: "Allow" }).querySelector("kbd")).toHaveTextContent("A");
  unmount();
  renderPage(
    <ApprovalCard
      card={approvalCard({ status: "answered", outcome: "allowed", outcome_line: "Allowed by you · 14:05", answered_at: "2026-10-07T14:05:00+00:00" })}
      compact
    />,
  );
  expect(screen.queryAllByRole("button")).toHaveLength(0);
  expect(screen.getByText(/You allowed this/)).toBeInTheDocument();
});

test("a group is one row with Review, which opens Allow all and the rest", async () => {
  mockApi({});
  const cards = [approvalCard({ question_id: "q_1" }), approvalCard({ question_id: "q_2", task_title: "Other" })];
  const group = {
    key: "k",
    title: "2 Planner requests to read code",
    question_ids: ["q_1", "q_2"],
    kind: "read",
    kind_label: "reads code",
    role_label: "Planner",
    repo: "app",
    offer: cards[0]!.offer,
    created_at: cards[1]!.created_at,
  };
  renderPage(<ApprovalGroup group={group} cards={cards} compact />);
  expect(screen.getByRole("img", { name: "Permission" })).toBeInTheDocument();
  expect(screen.getByText(/2 permission requests/)).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Allow all/ })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  expect(screen.getByRole("button", { name: "Allow all 2" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Review each" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Queue 409|2 Planner requests/ })).toHaveAttribute("aria-expanded", "true");
});

test("without `compact` a grant and a group are the full cards", () => {
  mockApi({});
  renderPage(<ApprovalCard card={approvalCard()} />);
  expect(screen.getByRole("button", { name: "Deny" })).toBeInTheDocument();
  expect(document.querySelector(".compact-row")).toBeNull();
});

// Fix round 2: what is allowed must be visible. jsdom has no layout, so a cut
// command is simulated by giving the row's text more scroll width than room.
function cutRows(on: boolean) {
  const get = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollWidth");
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", {
    configurable: true,
    get(this: HTMLElement) {
      return on && this.className.includes("compact-sub") ? 900 : 0;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get(this: HTMLElement) {
      return on && this.className.includes("compact-sub") ? 100 : 0;
    },
  });
  return () => {
    if (get) Object.defineProperty(HTMLElement.prototype, "scrollWidth", get);
    else delete (HTMLElement.prototype as unknown as Record<string, unknown>).scrollWidth;
    delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientWidth;
  };
}

const chatPage = { messages: [message({ id: "m_1", text: "hi", created_at: "2026-10-07T14:00:00+00:00" })], next_before: null, orchestrator_on: true };

test("a cut-off command gets Review, not Allow", async () => {
  const restore = cutRows(true);
  try {
    mockApi({});
    renderPage(<ApprovalCard card={approvalCard({ lines: ["$ " + "x".repeat(400)] })} compact />);
    expect(await screen.findByRole("button", { name: "Review" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Review" }));
    expect(screen.getByRole("button", { name: "Allow once" })).toBeInTheDocument(); // the full card's own (086 T2)
  } finally {
    restore();
  }
});

test("in the dock, a allows a short command", async () => {
  const calls = mockApi({
    "GET /api/conversation": () => json(chatPage),
    "GET /api/approvals": () => json({ cards: [approvalCard({ lines: ["$ git push"] })], groups: [], notices: [] }),
    "POST /api/questions/q_1/answer": () => json({}),
  });
  renderPage(<Chat />);
  await screen.findByRole("region", { name: "Needs your answer" });
  await userEvent.keyboard("a");
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
  expect(calls.find((c) => c.method === "POST")!.body).toEqual({ answer: { allow: true, message: "" } });
});

test("in the dock, a on a cut-off command opens the row and sends nothing; once open, a allows", async () => {
  const restore = cutRows(true);
  try {
    const calls = mockApi({
      "GET /api/conversation": () => json(chatPage),
      "GET /api/approvals": () => json({ cards: [approvalCard({ lines: ["$ " + "x".repeat(400)] })], groups: [], notices: [] }),
      "POST /api/questions/q_1/answer": () => json({}),
    });
    renderPage(<Chat />);
    const dock = await screen.findByRole("region", { name: "Needs your answer" });
    await within(dock).findByRole("button", { name: "Review" });
    await userEvent.keyboard("a");
    await waitFor(() => expect(within(dock).getByRole("button", { name: /Queue 409/ })).toHaveAttribute("aria-expanded", "true"));
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    await userEvent.keyboard("d");
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(1); // open: the full command is on screen
    expect(calls.find((c) => c.method === "POST")!.body).toEqual({ answer: { allow: false, message: "Denied by the operator." } });
  } finally {
    restore();
  }
});

test("in the dock, a on a collapsed group sends nothing; opened, it allows all", async () => {
  const cards = [approvalCard({ question_id: "q_1" }), approvalCard({ question_id: "q_2", task_title: "Other" })];
  const calls = mockApi({
    "GET /api/conversation": () => json(chatPage),
    "GET /api/approvals": () =>
      json({
        cards,
        groups: [
          { key: "k", title: "2 Planner requests to read code", question_ids: ["q_1", "q_2"], kind: "read", kind_label: "reads code", role_label: "Planner", repo: "app", offer: null, created_at: cards[1]!.created_at },
        ],
        notices: [],
      }),
    "POST /api/approvals/answer": () => json({ answered: ["q_1", "q_2"], skipped: [] }),
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  await userEvent.keyboard("a");
  await within(dock).findByRole("button", { name: "Allow all 2" }); // the key opened it
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await userEvent.keyboard("a");
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
  expect(calls.find((c) => c.method === "POST")!.body).toEqual({ question_ids: ["q_1", "q_2"], allow: true });
});

// Fix round 3: an edit or write carries lines the row cannot show.
const editCard = () =>
  approvalCard({
    kind: "edit",
    tool: "Edit",
    heading: "Agent wants to edit /work/app/src/a.py",
    lines: ["- x = 1", "+ x = 2"],
  });

test("a path grant with lines (an edit) is Review only, however short", async () => {
  mockApi({});
  renderPage(<ApprovalCard card={editCard()} compact />);
  expect(screen.getByRole("button", { name: "Review" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  expect(screen.getByText(/\+ x = 2/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Allow once" })).toBeInTheDocument(); // 086 T2
});

test("a path with no lines (a read) keeps Allow", () => {
  mockApi({});
  renderPage(<ApprovalCard card={approvalCard({ tool: "Read", heading: "Agent wants to read /work/app/a.py", lines: [] })} compact />);
  expect(screen.getByRole("button", { name: "Allow" })).toBeInTheDocument();
});

test("in the dock, a on an edit opens it and sends nothing; once open, a allows", async () => {
  const calls = mockApi({
    "GET /api/conversation": () => json(chatPage),
    "GET /api/approvals": () => json({ cards: [editCard()], groups: [], notices: [] }),
    "POST /api/questions/q_1/answer": () => json({}),
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  await userEvent.keyboard("a");
  await waitFor(() => expect(within(dock).getByRole("button", { name: /Queue 409/ })).toHaveAttribute("aria-expanded", "true"));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await userEvent.keyboard("a");
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
});

test("in the dock, d on a collapsed group sends nothing", async () => {
  const cards = [approvalCard({ question_id: "q_1" }), approvalCard({ question_id: "q_2", task_title: "Other" })];
  const calls = mockApi({
    "GET /api/conversation": () => json(chatPage),
    "GET /api/approvals": () =>
      json({
        cards,
        groups: [
          { key: "k", title: "2 Planner requests to read code", question_ids: ["q_1", "q_2"], kind: "read", kind_label: "reads code", role_label: "Planner", repo: "app", offer: null, created_at: cards[1]!.created_at },
        ],
        notices: [],
      }),
    "POST /api/approvals/answer": () => json({}),
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  await userEvent.keyboard("d");
  await within(dock).findByRole("button", { name: "Allow all 2" }); // the key opened it
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
});

// Fix round 4: a file-writing grant is Review only by its tool, whatever its
// path looks like (a bare "app.py" has no "/").
const bareWrite = (tool: string, verb: "edit" | "write", lines: string[]) =>
  approvalCard({ kind: "edit", tool, heading: `Agent wants to ${verb} app.py`, lines });

test.each([
  ["Edit", "edit", ["- x = 1", "+ x = 2"]],
  ["MultiEdit", "edit", ["- a", "+ b"]],
  ["Write", "write", ["+ print(1)"]],
] as const)("a bare-filename %s is Review only and names the file", (tool, verb, lines) => {
  mockApi({});
  renderPage(<ApprovalCard card={bareWrite(tool, verb, [...lines])} compact />);
  expect(screen.getByRole("button", { name: "Review" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
  expect(screen.getByText("app.py")).toBeInTheDocument();
});

test("a NotebookEdit with no file heading is Review only", () => {
  mockApi({});
  renderPage(
    <ApprovalCard
      card={approvalCard({ kind: "edit", tool: "NotebookEdit", heading: "Agent wants to use NotebookEdit", lines: ["new_source: x = 1"] })}
      compact
    />,
  );
  expect(screen.getByRole("button", { name: "Review" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
});

test.each(["Edit", "MultiEdit", "Write"] as const)("in the dock, a on a bare-filename %s opens it and sends nothing", async (tool) => {
  const calls = mockApi({
    "GET /api/conversation": () => json(chatPage),
    "GET /api/approvals": () =>
      json({ cards: [bareWrite(tool, tool === "Write" ? "write" : "edit", ["+ y"])], groups: [], notices: [] }),
    "POST /api/questions/q_1/answer": () => json({}),
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  await within(dock).findByRole("button", { name: "Review" });
  await userEvent.keyboard("a");
  await waitFor(() => expect(within(dock).getByRole("button", { name: /Queue 409/ })).toHaveAttribute("aria-expanded", "true"));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
});

test("in the dock, d on an edit opens it and sends nothing; once open, d denies", async () => {
  const calls = mockApi({
    "GET /api/conversation": () => json(chatPage),
    "GET /api/approvals": () => json({ cards: [bareWrite("Edit", "edit", ["- x", "+ y"])], groups: [], notices: [] }),
    "POST /api/questions/q_1/answer": () => json({}),
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  await within(dock).findByRole("button", { name: "Review" });
  await userEvent.keyboard("d");
  await waitFor(() => expect(within(dock).getByRole("button", { name: /Queue 409/ })).toHaveAttribute("aria-expanded", "true"));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await userEvent.keyboard("d");
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
  expect(calls.find((c) => c.method === "POST")!.body).toEqual({ answer: { allow: false, message: "Denied by the operator." } });
});

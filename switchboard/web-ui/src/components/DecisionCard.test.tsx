// repolish Task 19: the one action-card frame (spec §13.3).
//
// Failure modes written down first:
// 1. a fourth button renders;
// 2. an approval card loses its exact command line or its 409 handling;
// 3. a delivery card appears twice after a refetch;
// 4. an answered card keeps its buttons;
// 5. "Answered on Telegram" shows for a dashboard answer.
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router";
import type { Delivered } from "../api/types";
import { Chat } from "../pages/Chat";
import { approvalCard, message, question } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { DecisionCard, deliveryCards, resolvedText } from "./DecisionCard";
import { ApprovalCard } from "./ApprovalCard";
import { ChatQuestionCard } from "./QuestionCard";

describe("DecisionCard (repolish Task 19)", () => {
  it("renders at most three choices", () => {
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    const choices = ["A", "B", "C", "D"].map((label) => ({ label, onChoose: vi.fn() }));
    render(<DecisionCard kind="question" avatar={{ role: "build", status: "needs_you" }} title="Builder has a question" choices={choices} />);
    expect(screen.getAllByRole("button")).toHaveLength(3);
    error.mockRestore();
  });
  it("collapses when resolved", () => {
    render(<DecisionCard kind="grant" avatar={{ role: "build", status: "done" }} title="Builder wants to run a command" choices={[{ label: "Allow", onChoose: vi.fn() }]} resolved={{ text: "You allowed this", at: "2026-10-08T14:14:00Z" }} />);
    expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
    expect(screen.getByText(/You allowed this ·/)).toBeInTheDocument();
  });
  it("delivery cards are keyed by task", () => {
    const d = { task_id: "t_1", title: "Docs PR: fix docs drift (x)", pr: { url: "https://github.com/o/r/pull/1", number: 1 }, delivered_at: "2026-10-08T10:00:00Z" };
    expect(deliveryCards([d, d] as never, new Set())).toHaveLength(1);
    expect(deliveryCards([d] as never, new Set(["t_1"]))[0]?.resolved).toBeTruthy();
  });
  it("resolved text names the surface", () => {
    expect(resolvedText({ answered_via: "telegram", answer: { action: "allow" } } as never)).toBe("Answered on Telegram");
    expect(resolvedText({ answered_via: "api", answer: { action: "allow" } } as never)).toBe("You allowed this");
    expect(resolvedText({ answered_via: "api", answer: { action: "deny" } } as never)).toBe("You denied this");
    expect(resolvedText({ answered_via: "api", answer: {} } as never)).toBe("You answered");
  });
  it("a permission answer ({allow}) reads allowed or denied; a dashboard answer never says Telegram", () => {
    expect(resolvedText({ answered_via: "dashboard", answer: { allow: true } } as never)).toBe("You allowed this");
    expect(resolvedText({ answered_via: "dashboard", answer: { allow: false } } as never)).toBe("You denied this");
    expect(resolvedText({ status: "cancelled", answered_via: null, answer: null } as never)).toBe("Cancelled");
  });
  it("more links render beside the choices", () => {
    render(
      <MemoryRouter>
        <DecisionCard
          kind="question"
          avatar={{ role: null, status: "needs_you" }}
          title="Decision"
          choices={[{ label: "A", onChoose: vi.fn() }]}
          more={[{ label: "More…", href: "/questions/q_1" }]}
        />
      </MemoryRouter>,
    );
    expect(screen.getByRole("link", { name: "More…" })).toHaveAttribute("href", "/questions/q_1");
  });
});

describe("ApprovalCard through the frame (repolish Task 19)", () => {
  it("keeps every line of the exact command and three choices", () => {
    mockApi({});
    renderPage(<ApprovalCard card={approvalCard()} />);
    expect(screen.getByText(/\$ cat docs\/ledger\.md/)).toHaveTextContent("$ cat docs/ledger.md $ grep -n TODO src/a.py");
    // 086 T2: Deny, Allow once, then Always behind "More options"
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([
      "DenyD",
      "Allow onceA",
      "More options",
    ]);
  });
  it("a 409 (answered elsewhere) shows the server's reason", async () => {
    mockApi({ "POST /api/questions/q_1/answer": () => json({ detail: "question q_1 is already answered" }, 409) });
    renderPage(<ApprovalCard card={approvalCard()} />);
    await userEvent.click(screen.getByRole("button", { name: "Allow once" })); // 086 T2
    expect(await screen.findByRole("alert")).toHaveTextContent("question q_1 is already answered");
  });
});

function decision(labels: string[]) {
  return question({
    id: "q_d",
    run_id: "r_1",
    kind: "decision",
    body: { questions: [{ question: "Which way?", options: labels.map((label) => ({ label })) }] },
  });
}

describe("the chat question card (repolish Task 19)", () => {
  it("three or fewer options are all choices, answered as the page answers", async () => {
    const calls = mockApi({ "POST /api/questions/q_d/answer": () => json({}) });
    renderPage(<ChatQuestionCard question={decision(["Left", "Right"])} />);
    await userEvent.click(screen.getByRole("button", { name: "Right" }));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]!.body).toEqual({ answer: { answers: { "Which way?": "Right" } } });
    expect(screen.queryByRole("link", { name: "More…" })).toBeNull();
  });
  it("more than three: the first two plus More…, which opens the question page", () => {
    mockApi({});
    renderPage(<ChatQuestionCard question={decision(["A", "B", "C", "D"])} />);
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["A", "B"]);
    expect(screen.getByRole("link", { name: "More…" })).toHaveAttribute("href", "/questions/q_d");
  });
  it("answered: one line, no buttons", () => {
    mockApi({});
    renderPage(
      <ChatQuestionCard
        question={question({
          id: "q_t",
          kind: "approval",
          status: "answered",
          answer: { allow: true },
          answered_by: "operator",
          answered_via: "telegram",
          answered_at: "2026-10-08T14:14:00Z",
        })}
      />,
    );
    expect(screen.queryAllByRole("button")).toHaveLength(0);
    expect(screen.getByText(/Answered on Telegram ·/)).toBeInTheDocument();
  });
  it("a run approval: Allow and Deny with the page's answer shapes", async () => {
    const calls = mockApi({ "POST /api/questions/q_a/answer": () => json({}) });
    renderPage(<ChatQuestionCard question={question({ id: "q_a", kind: "approval" })} />);
    expect(screen.getByText("git push", { exact: false })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Deny" }));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]!.body).toEqual({ answer: { allow: false, message: "Denied by the operator." } });
  });
});

const conv = {
  messages: [message({ id: "m_1", text: "first", created_at: "2026-10-08T09:00:00+00:00" })],
  next_before: null,
  orchestrator_on: true,
};

function shipped(overrides: Partial<Delivered> = {}): Delivered {
  return {
    task_id: "t_9",
    title: "Docs PR: fix docs drift against the code (schema 11)",
    short_title: "Fix docs drift against the code",
    task_status: "delivered",
    pr: { number: 12, url: "https://github.com/o/r/pull/12", draft: false, not_approved: false, adopted: false, head_sha: "f" },
    workflow_id: "w_9",
    delivered_at: "2026-10-08T10:00:00+00:00",
    ...overrides,
  } as Delivered;
}

describe("delivery cards in the chat (repolish Task 19)", () => {
  it("one card per delivered task, at delivered_at; a refetch never adds a second", async () => {
    let inbox = { questions: [], runs: [], delivered: [shipped()], stack_reviews: [] };
    const { client } = renderWith(() => inbox);
    const card = await screen.findByRole("article", { name: "PR ready" });
    // CLI Chat Task 6: the full task title (CSS cuts it to the row), all of it on hover
    const heading = within(card).getByRole("heading", { name: "PR ready: Docs PR: fix docs drift against the code (schema 11)" });
    expect(heading).toHaveAttribute("title", "PR ready: Docs PR: fix docs drift against the code (schema 11)");
    inbox = { ...inbox, delivered: [shipped(), shipped({ workflow_id: "w_old" })] };
    await client.refetchQueries();
    expect(screen.getAllByRole("article", { name: "PR ready" })).toHaveLength(1);
  });
  it("Review opens the task; Open PR opens the PR in a new tab; Ask for changes fills the composer", async () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    renderWith(() => ({ questions: [], runs: [], delivered: [shipped()], stack_reviews: [] }));
    const card = await screen.findByRole("article", { name: "PR ready" });
    await userEvent.click(within(card).getByRole("button", { name: "Open PR" }));
    expect(open).toHaveBeenCalledWith("https://github.com/o/r/pull/12", "_blank", "noopener");
    await userEvent.click(within(card).getByRole("button", { name: "Ask for changes" }));
    const box = screen.getByLabelText("Message to the orchestrator");
    expect(box).toHaveValue("About Fix docs drift against the code: ");
    expect(box).toHaveFocus();
    await userEvent.click(within(card).getByRole("button", { name: "Review" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/tasks/t_9");
  });
  it("a done task (Core closes every delivered task) keeps its choices", async () => {
    renderWith(() => ({ questions: [], runs: [], delivered: [shipped({ task_status: "done" })], stack_reviews: [] }));
    const card = await screen.findByRole("article", { name: "PR ready" });
    expect(within(card).getAllByRole("button")).toHaveLength(3);
  });
  it("a cancelled task's card is one line reading Closed", async () => {
    renderWith(() => ({ questions: [], runs: [], delivered: [shipped({ task_status: "cancelled" })], stack_reviews: [] }));
    const card = await screen.findByRole("article", { name: "PR ready" });
    expect(within(card).queryAllByRole("button")).toHaveLength(0);
    expect(within(card).getByText(/Closed ·/)).toBeInTheDocument();
  });
});

function renderWith(inbox: () => unknown) {
  mockApi({
    "GET /api/conversation": () => json(conv),
    "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }),
    "GET /api/inbox": () => json(inbox()),
  });
  return renderPage(<Chat />);
}

// 075 Task 3: a server button shows that it works. Failure modes: a tap in
// flight looks like nothing happened; a second tap sends again; the compact
// row's own button stays live while the card's are off.
describe("DecisionCard busy (075 Task 3)", () => {
  it("disables every choice and says Sending… while an answer is in flight", () => {
    const allow = vi.fn();
    const avatar = { role: "build", status: "needs_you" } as const;
    const choices = [{ label: "Deny", onChoose: vi.fn() }, { label: "Allow", tone: "primary" as const, onChoose: allow }];
    const { rerender } = render(<DecisionCard kind="grant" avatar={avatar} title="Builder wants to run a command" choices={choices} busy />);
    for (const b of screen.getAllByRole("button")) expect(b).toBeDisabled();
    expect(screen.getByRole("button", { name: "Allow" }).closest(".action-choices")).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");
    rerender(<DecisionCard kind="grant" avatar={avatar} title="Builder wants to run a command" choices={choices} />);
    expect(screen.getByRole("button", { name: "Allow" })).toBeEnabled();
    expect(screen.queryByRole("status")).toBeNull();
  });
  it("disables the compact row's action too", () => {
    const row = { kind: "Permission", icon: "grant" as const, headline: "T", preview: "Builder", expanded: false, onToggle: vi.fn(), action: { label: "Allow", onChoose: vi.fn() } };
    render(<DecisionCard kind="grant" avatar={{ role: "build", status: "needs_you" }} title="t" choices={[]} compact={row} busy />);
    expect(screen.getByRole("button", { name: "Allow" })).toBeDisabled();
  });
});
// end 075 Task 3

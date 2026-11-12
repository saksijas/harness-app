/*
 * 086 T2: the permission prompt (spec §2, R11 to R16), in the inbox's
 * QuestionCard (the chat's ApprovalCard shares its action block; see
 * ApprovalCard.test.tsx).
 *
 * Failure modes this file pins (written before the component):
 * 1. The prompt shows a command other than Core's (the client's summary
 *    while Core's card is there).
 * 2. Always sends a grant shape from the client instead of only the id.
 * 3. Always is reached by accident: open by default, focusable while closed,
 *    pressed by a or d, or placed before Allow once.
 * 4. A destructive command gets the calm Allow once and the disclosure.
 * 5. The card read fails or is slow and the prompt shows nothing it can be
 *    answered from (or still offers the disclosure).
 * 6. The question was answered elsewhere while the prompt was open, and it
 *    keeps offering buttons.
 * 7. A question that is not a card (offer null, a run's approval) shows a
 *    disclosure that cannot work.
 * 8. (review) In the chat, a destructive command gets a one-tap Allow on
 *    its row or the dock's `a`, or a group's open "Always allow" covers a
 *    destructive member.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { approvalCard, question } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { QuestionCard } from "./QuestionCard";
import { ApprovalCard, ApprovalGroup } from "./ApprovalCard";
import { Chat } from "../pages/Chat";

const CARD = "GET /api/approvals/q_1";
const ANSWER = "POST /api/questions/q_1/answer";
const ALWAYS = "POST /api/approvals/q_1/always";
const CORE_LINE = "$ git push --force-with-lease origin main";
const FALLBACK = "Showing the agent's request; the exact command could not be loaded";

function buttons(): string[] {
  return screen.getAllByRole("button").map((b) => b.textContent ?? "");
}

const pushCard = (over: Parameters<typeof approvalCard>[0] = {}) =>
  approvalCard({ lines: [CORE_LINE], kind: "command", kind_label: "runs a command", ...over });

test("Core's exact lines, not the client's summary; Deny comes before Allow once", async () => {
  mockApi({ [CARD]: () => json(pushCard({ description: "<b>push it</b>" })) });
  renderPage(<QuestionCard question={question()} />);
  expect(await screen.findByText(CORE_LINE)).toBeInTheDocument();
  expect(screen.queryByText("$ git push")).toBeNull(); // the client's guess is gone
  expect(screen.getByText(/Agent's note \(its own words\)/)).toHaveTextContent("<b>push it</b>");
  expect(document.querySelector("b")).toBeNull();
  expect(buttons()).toEqual(["Deny", "Allow once", "More options"]);
  expect(screen.getByRole("textbox", { name: "Note to the agent (optional)" })).toBeInTheDocument();
});

test("the disclosure is closed by default and Always is not focusable while closed", async () => {
  mockApi({ [CARD]: () => json(pushCard()) });
  renderPage(<QuestionCard question={question()} />);
  const more = await screen.findByRole("button", { name: "More options" });
  expect(more).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("button", { name: "Always allow" })).toBeNull();
  // tab through the whole card: Always is never a stop
  const stops: string[] = [];
  for (let i = 0; i < 8; i += 1) {
    await userEvent.tab();
    stops.push((document.activeElement as HTMLElement | null)?.textContent ?? "");
  }
  expect(stops).not.toContain("Always allow");
  expect(document.activeElement).not.toBe(screen.queryByRole("button", { name: "Always allow" }));
});

test("opened, it shows Core's offer, its kinds and where to revoke; Always posts only the id", async () => {
  const calls = mockApi({
    [CARD]: () => json(pushCard()),
    [ALWAYS]: () =>
      json({ grant: {}, answered_questions: ["q_1"], text: "Always allowing reading code (grant gr_1): answered 1 waiting request." }),
  });
  renderPage(<QuestionCard question={question()} />);
  const more = await screen.findByRole("button", { name: "More options" });
  await userEvent.click(more);
  expect(more).toHaveAttribute("aria-expanded", "true");
  const panel = screen.getByRole("group", { name: "More options" });
  expect(more).toHaveAttribute("aria-controls", panel.id);
  expect(within(panel).getByText("Always allow reading code for Planner on app")).toBeInTheDocument();
  expect(within(panel).getByText("read, bash_read")).toBeInTheDocument();
  expect(within(panel).getByText("Revoke it in Settings › Repositories")).toBeInTheDocument();
  await userEvent.click(within(panel).getByRole("button", { name: "Always allow" }));
  expect(await screen.findByText(/answered 1 waiting request/)).toBeInTheDocument();
  expect(calls.filter((c) => c.method === "POST")).toEqual([
    { method: "POST", path: "/api/approvals/q_1/always", body: undefined },
  ]);
});

test("a and d press Allow once and Deny, never Always, even with the disclosure open", async () => {
  const calls = mockApi({
    [CARD]: () => json(pushCard()),
    [ANSWER]: () => json(question({ status: "answered" })),
    [ALWAYS]: () => json({ grant: {}, answered_questions: [], text: "no" }),
  });
  const first = renderPage(<QuestionCard question={question()} focused />);
  await userEvent.click(await screen.findByRole("button", { name: "More options" }));
  await userEvent.keyboard("a");
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
  first.unmount();
  renderPage(<QuestionCard question={question()} focused />);
  await userEvent.click(await screen.findByRole("button", { name: "More options" }));
  (document.activeElement as HTMLElement | null)?.blur();
  await userEvent.keyboard("d");
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(2));
  const posts = calls.filter((c) => c.method === "POST");
  expect(posts.map((c) => [c.path, (c.body as { answer: { allow: boolean } }).answer.allow])).toEqual([
    ["/api/questions/q_1/answer", true],
    ["/api/questions/q_1/answer", false],
  ]);
  expect(calls.some((c) => c.path.endsWith("/always"))).toBe(false);
});

test("a destructive card: Allow once is danger, the word says so, and there is no disclosure", async () => {
  mockApi({ [CARD]: () => json(pushCard({ lines: ["$ rm -rf build/"], destructive: true })) });
  renderPage(<QuestionCard question={question()} />);
  expect(await screen.findByText("$ rm -rf build/")).toBeInTheDocument();
  expect(screen.getByText("Destructive")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Allow once" })).toHaveAttribute("data-variant", "danger");
  expect(screen.queryByRole("button", { name: "More options" })).toBeNull();
  expect(buttons()).toEqual(["Deny", "Allow once"]);
});

test("a failed card read falls back to the agent's request, answerable, with no disclosure", async () => {
  const calls = mockApi({
    [CARD]: () => json({ detail: "boom" }, 500),
    [ANSWER]: () => json(question({ status: "answered" })),
  });
  renderPage(<QuestionCard question={question()} />);
  expect(await screen.findByText(FALLBACK)).toBeInTheDocument();
  expect(screen.getByText("$ git push")).toBeInTheDocument(); // the agent's request, labelled
  expect(buttons()).toEqual(["Deny", "Allow once"]);
  await userEvent.click(screen.getByRole("button", { name: "Allow once" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
});

test("while the card loads, the agent's request is answerable and no disclosure shows", () => {
  mockApi({ [CARD]: () => new Promise<Response>(() => {}) });
  renderPage(<QuestionCard question={question()} />);
  expect(screen.getByText("Loading the exact command…")).toBeInTheDocument();
  expect(buttons()).toEqual(["Deny", "Allow once"]);
});

test("no offer (web tools, Codex, outside the worktree): no disclosure", async () => {
  mockApi({ [CARD]: () => json(pushCard({ offer: null })) });
  renderPage(<QuestionCard question={question()} />);
  expect(await screen.findByText(CORE_LINE)).toBeInTheDocument();
  expect(buttons()).toEqual(["Deny", "Allow once"]);
});

test("a run's approval question is not a card: no read, no disclosure, no fallback label", () => {
  const calls = mockApi({});
  renderPage(<QuestionCard question={question({ kind: "approval" })} />);
  expect(buttons()).toEqual(["Deny", "Allow once"]);
  expect(screen.queryByText(FALLBACK)).toBeNull();
  expect(calls.filter((c) => c.path.startsWith("/api/approvals"))).toEqual([]);
});

test("answered elsewhere while open: the prompt collapses to Core's answered line", async () => {
  mockApi({
    [CARD]: () =>
      json(pushCard({ status: "answered", outcome: "auto", outcome_line: "Auto-allowed by grant: reading code for Planner runs on app" })),
  });
  renderPage(<QuestionCard question={question()} />);
  expect(await screen.findByText("Auto-allowed by grant: reading code for Planner runs on app")).toBeInTheDocument();
  expect(screen.queryAllByRole("button")).toHaveLength(0);
});

test("chat row: a destructive command is Review only, never a one-tap Allow", async () => {
  mockApi({});
  renderPage(<ApprovalCard card={pushCard({ lines: ["$ rm -rf build/"], destructive: true })} compact />);
  expect(screen.getByRole("button", { name: "Review" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Review" }));
  expect(screen.getByRole("button", { name: "Allow once" })).toHaveAttribute("data-variant", "danger");
  expect(screen.queryByRole("button", { name: "More options" })).toBeNull();
});

test("dock: a on a destructive row opens it and sends nothing", async () => {
  const card = pushCard({ lines: ["$ rm -rf build/"], destructive: true });
  const calls = mockApi({
    "GET /api/conversation": () => json({ messages: [], next_before: null, orchestrator_on: true }),
    "GET /api/approvals": () => json({ cards: [card], groups: [], notices: [] }),
    "POST /api/questions/q_1/answer": () => json({}),
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  await within(dock).findByRole("button", { name: "Review" });
  await userEvent.keyboard("a");
  await waitFor(() => expect(within(dock).getByRole("button", { name: /Queue 409/ })).toHaveAttribute("aria-expanded", "true"));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
});

test("a group with a destructive member shows no Always", () => {
  mockApi({});
  const cards = [pushCard({ question_id: "q_1" }), pushCard({ question_id: "q_2", destructive: true })];
  const group = {
    key: "k",
    title: "2 Planner requests to run a command",
    question_ids: ["q_1", "q_2"],
    kind: "command",
    kind_label: "runs a command",
    role_label: "Planner",
    repo: "app",
    offer: cards[0]!.offer,
    created_at: cards[1]!.created_at,
  };
  renderPage(<ApprovalGroup group={group} cards={cards} />);
  expect(screen.getByRole("button", { name: "Allow all 2" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Always allow/ })).toBeNull();
});

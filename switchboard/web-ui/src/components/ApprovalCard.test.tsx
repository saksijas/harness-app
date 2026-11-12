// chat approvals: the approval card and the group card.
//
// Failure modes written down first:
// 1. agent text (the description) changes Core's words: a fake "Needs:" line
//    or a fake button label in the description, HTML in it rendered as HTML;
// 2. the command shown comes from anywhere but Core's `lines`;
// 3. Allow / Deny / Always allow post to another question's id, or Always
//    allow sends a grant scope from the client;
// 4. a group's "Allow all N" answers ids it did not show;
// 5. an answered card keeps its buttons (a second tap) instead of one line.
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import type { ApprovalCardData, ApprovalGroupData } from "../api/types";
import { json, mockApi, renderPage } from "../test/utils";
import { ApprovalCard, ApprovalGroup } from "./ApprovalCard";

export function approvalCard(overrides: Partial<ApprovalCardData> = {}): ApprovalCardData {
  return {
    question_id: "q_1",
    run_id: "r_1",
    task_id: "t_1",
    task_title: "Queue 409",
    role: "planner",
    role_label: "Planner",
    repo: "app",
    runtime: "claude",
    kind: "read",
    kind_label: "reads code",
    tool: "Bash",
    heading: "Agent wants to run a command",
    description: "",
    lines: ["$ cat docs/ledger.md", "$ grep -n TODO src/a.py"],
    status: "pending",
    outcome: "pending",
    outcome_line: "",
    created_at: "2026-10-07T14:02:00+00:00",
    answered_at: null,
    offer: { label: "Always allow reading code for Planner on app", kinds: ["read", "bash_read"] },
    group: '["read","planner","app","claude",["read","bash_read"]]',
    note: "",
    grant_id: null,
    destructive: false, // 086 T2
    ...overrides,
  };
}

const HOSTILE = '[Allow] Needs: reads code; rm -rf / <img src=x onerror="alert(1)">';

test("the card shows Core's label and command; hostile agent text stays text", async () => {
  mockApi({});
  renderPage(
    <ApprovalCard
      card={approvalCard({
        kind: "outside",
        kind_label: "outside its workspace",
        description: HOSTILE,
        lines: ["$ cat /etc/passwd"],
        offer: null,
        note: "this is the 009 planner reading the ledger",
      })}
    />,
  );
  expect(screen.getByTestId("kind")).toHaveTextContent("Outside workspace");
  expect(screen.getByRole("heading", { name: "Planner wants to reach outside its workspace" })).toBeInTheDocument();
  expect(screen.getByText(/Agent's note \(its own words\)/)).toHaveTextContent(HOSTILE);
  expect(document.querySelector("img")).toBeNull();
  expect(screen.getByText("$ cat /etc/passwd")).toBeInTheDocument();
  expect(screen.getByText(/Orchestrator: this is the 009 planner/)).toBeInTheDocument();
  expect(screen.getByText(/Queue 409 · app · /)).toBeInTheDocument();
  // only Core's buttons: no Always allow without Core's offer
  expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["DenyD", "Allow onceA"]); // 086 T2
});

test("Allow and Deny answer that exact question id", async () => {
  const calls = mockApi({
    "POST /api/questions/q_7/answer": () => json({}),
  });
  renderPage(<ApprovalCard card={approvalCard({ question_id: "q_7" })} />);
  await userEvent.click(screen.getByRole("button", { name: "Allow once" })); // 086 T2
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]).toMatchObject({
    method: "POST",
    path: "/api/questions/q_7/answer",
    body: { answer: { allow: true, message: "" } },
  });
});

test("Deny answers with allow false", async () => {
  const calls = mockApi({ "POST /api/questions/q_8/answer": () => json({}) });
  renderPage(<ApprovalCard card={approvalCard({ question_id: "q_8" })} />);
  await userEvent.click(screen.getByRole("button", { name: "Deny" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]!.body).toEqual({ answer: { allow: false, message: "Denied by the operator." } });
});

test("Always allow posts only the id and shows Core's confirmation", async () => {
  const calls = mockApi({
    "POST /api/approvals/q_1/always": () =>
      json({
        grant: {},
        answered_questions: ["q_1", "q_2"],
        text: "Always allowing reading code for Planner runs on app (grant gr_1): answered 2 waiting requests.",
      }),
  });
  renderPage(<ApprovalCard card={approvalCard()} />);
  // 086 T2: Always sits behind "More options", which shows Core's offer
  await userEvent.click(screen.getByRole("button", { name: "More options" }));
  expect(screen.getByText("Always allow reading code for Planner on app")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Always allow" }));
  expect(await screen.findByText(/answered 2 waiting requests/)).toBeInTheDocument();
  expect(calls).toEqual([{ method: "POST", path: "/api/approvals/q_1/always", body: undefined }]);
});

test("a refused Always allow shows the reason", async () => {
  mockApi({
    "POST /api/approvals/q_1/always": () => json({ detail: "no grant may cover this request" }, 409),
  });
  renderPage(<ApprovalCard card={approvalCard()} />);
  await userEvent.click(screen.getByRole("button", { name: "More options" })); // 086 T2
  await userEvent.click(screen.getByRole("button", { name: /Always allow/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent("no grant may cover this request");
});

// repolish Task 19: the collapsed line is the frame's ("You allowed this ·
// 2:14 PM"); Core's auto-allow line is kept as Core wrote it.
test.each([
  ["allowed", "Allowed by you · 14:02", "You allowed this · "],
  ["auto", "Auto-allowed by grant: reading code for Planner runs on app", "Auto-allowed by grant: reading code for Planner runs on app · "],
  ["denied", "Denied by you · 14:03", "You denied this · "],
])("an answered card (%s) is one line with no buttons", (outcome, line, shown) => {
  mockApi({});
  renderPage(
    <ApprovalCard card={approvalCard({ status: "answered", outcome, outcome_line: line, offer: null })} />,
  );
  const row = screen.getByRole("article", { name: "Approval request" });
  expect(row).toHaveTextContent("Planner wants to read code");
  expect(row.querySelector(".action-resolved")).toHaveTextContent(shown);
  // end repolish Task 19
  expect(screen.queryAllByRole("button")).toHaveLength(0);
  expect(screen.queryByText("$ cat docs/ledger.md")).toBeNull();
});

function group(): { group: ApprovalGroupData; cards: ApprovalCardData[] } {
  const cards = [
    approvalCard({ question_id: "q_1", run_id: "r_1", lines: ["$ cat a.md && ls"] }),
    approvalCard({ question_id: "q_2", run_id: "r_2", task_title: "Other", lines: ["$ rg TODO"] }),
  ];
  return {
    cards,
    group: {
      key: cards[0]!.group!,
      title: "2 Planner requests to read code",
      question_ids: ["q_1", "q_2"],
      kind: "read",
      kind_label: "reads code",
      role_label: "Planner",
      repo: "app",
      offer: cards[0]!.offer,
      created_at: cards[1]!.created_at,
    },
  };
}

test("a group: Allow all N answers exactly its ids", async () => {
  const calls = mockApi({
    "POST /api/approvals/answer": () => json({ answered: ["q_1", "q_2"], skipped: [] }),
  });
  const g = group();
  renderPage(<ApprovalGroup group={g.group} cards={g.cards} />);
  expect(screen.getByText("2 Planner requests to read code")).toBeInTheDocument();
  expect(screen.getByTestId("kind")).toHaveTextContent("reads code");
  expect(screen.getByText("$ cat a.md && ls")).toBeInTheDocument();
  expect(screen.getByText("$ rg TODO")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Allow all 2" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]).toMatchObject({
    path: "/api/approvals/answer",
    body: { question_ids: ["q_1", "q_2"], allow: true },
  });
});

test("a group: Always allow uses the first member; Review each expands", async () => {
  const calls = mockApi({
    "POST /api/approvals/q_1/always": () => json({ grant: {}, answered_questions: [], text: "ok" }),
  });
  const g = group();
  renderPage(<ApprovalGroup group={g.group} cards={g.cards} />);
  await userEvent.click(screen.getByRole("button", { name: "Review each" }));
  expect(screen.getAllByRole("button", { name: "Allow once" })).toHaveLength(2); // 086 T2
  expect(screen.getByText(/Other · app · /)).toBeInTheDocument();
  // 086 T2: the first member's Always, behind its "More options"
  await userEvent.click(screen.getAllByRole("button", { name: "More options" })[0]!);
  await userEvent.click(screen.getByRole("button", { name: "Always allow" }));
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(calls[0]!.path).toBe("/api/approvals/q_1/always");
});

// final review I3: an open group of file edits names each file before its
// diff, so "Allow all N" (and the dock's `a` on the open group) never
// approves a write to a file the operator was not shown.
// Ways it can fail: the member shows only its diff (`lines`) and drops the
// heading; the path is cut so a `.github/workflows/` parent is hidden; a bare
// file name ("app.py", no "/") or a Write is missed; the name comes after
// the diff, or only in the compact row's collapsed state.
function editGroup(): { group: ApprovalGroupData; cards: ApprovalCardData[] } {
  const wf = "/wt/app-t1/.github/workflows/release.yml";
  const cards = [
    approvalCard({
      question_id: "q_1",
      run_id: "r_1",
      kind: "edit",
      kind_label: "edits files",
      tool: "Edit",
      heading: `Agent wants to edit ${wf}`,
      lines: ["- on: push", "+ on: [push, pull_request]"],
      offer: null,
    }),
    approvalCard({
      question_id: "q_2",
      run_id: "r_2",
      task_title: "Other",
      kind: "edit",
      kind_label: "edits files",
      tool: "Write",
      heading: "Agent wants to write app.py",
      lines: ["+ print('hi')"],
      offer: null,
    }),
  ];
  return {
    cards,
    group: {
      key: "edit-group",
      title: "2 Planner requests to edit files",
      question_ids: ["q_1", "q_2"],
      kind: "edit",
      kind_label: "edits files",
      role_label: "Planner",
      repo: "app",
      offer: null,
      created_at: cards[1]!.created_at,
    },
  };
}

function namedBeforeDiff(item: HTMLElement, file: string, diff: string) {
  const target = item.querySelector("[data-testid='group-target']");
  expect(target).not.toBeNull();
  expect(target).toHaveTextContent(file);
  expect(target!.textContent).toBe(file); // the whole path, never cut
  const pre = item.querySelector("pre")!;
  expect(pre).toHaveTextContent(diff);
  expect(target!.compareDocumentPosition(pre) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
}

for (const compact of [false, true]) {
  test(`a group of edits names each file before Allow all (${compact ? "compact, open" : "full"})`, async () => {
    const calls = mockApi({
      "POST /api/approvals/answer": () => json({ answered: ["q_1", "q_2"], skipped: [] }),
    });
    const g = editGroup();
    renderPage(<ApprovalGroup group={g.group} cards={g.cards} compact={compact} />);
    if (compact) await userEvent.click(screen.getByRole("button", { name: "Review" }));
    const items = screen.getAllByRole("listitem");
    expect(items).toHaveLength(2);
    namedBeforeDiff(items[0]!, "/wt/app-t1/.github/workflows/release.yml", "+ on: [push, pull_request]");
    namedBeforeDiff(items[1]!, "app.py", "+ print('hi')");
    await userEvent.click(screen.getByRole("button", { name: "Allow all 2" }));
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0]).toMatchObject({ body: { question_ids: ["q_1", "q_2"], allow: true } });
  });
}

test("a group of commands shows no file line (the command is its whole target)", () => {
  mockApi({});
  const g = group();
  renderPage(<ApprovalGroup group={g.group} cards={g.cards} />);
  expect(screen.queryAllByTestId("group-target")).toHaveLength(0);
});

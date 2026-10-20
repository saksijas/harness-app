// chat approvals: the cards in the orchestrator thread.
//
// Failure modes written down first:
// 1. cards out of time order, or a grouped card shown twice (alone and in
//    its group);
// 2. a live answer (the other surface) leaves the card pending;
// 3. `a` / `d` answer while the operator types, with text in the box, or
//    answer an older card than the newest;
// 4. the shortcuts break Enter-to-send;
// 5. another operator question (a plan gate) is missing from the thread, or
//    a routine question nobody escalated is shown.
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import type { Approvals } from "../api/types";
import { approvalCard, event, message, question } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Chat } from "./Chat";

const page = {
  messages: [
    message({ id: "m_1", text: "first", created_at: "2026-10-07T14:00:00+00:00" }),
    message({
      id: "m_2",
      direction: "orch_to_user",
      text: "later",
      created_at: "2026-10-07T14:05:00+00:00",
    }),
  ],
  next_before: null,
  orchestrator_on: true,
};

const one: Approvals = {
  cards: [approvalCard({ question_id: "q_1", created_at: "2026-10-07T14:02:00+00:00" })],
  groups: [],
  notices: [],
};

function rows(): string[] {
  const list = screen.getByRole("list", { name: "Conversation" });
  return Array.from(list.children)
    .filter((li) => !li.classList.contains("day"))
    .map((li) => (li.textContent ?? "").slice(0, 30));
}

test("cards sit in the thread in time order, with other operator questions", async () => {
  mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () =>
      json({
        ...one,
        notices: [
          { id: "n1", at: "2026-10-07T14:03:00+00:00", grant_id: "gr_1", text: "Always allowing X" },
        ],
      }),
    "GET /api/inbox": () =>
      json({
        questions: [
          question({ id: "q_1" }), // the permission card itself: not twice
          question({
            id: "q_gate",
            run_id: null,
            workflow_id: "w_1",
            kind: "approval",
            body: { gate: "plan", summary_plain: "Plan v1" },
            task_title: "Plan task",
            created_at: "2026-10-07T14:04:00+00:00",
          }),
          question({
            id: "q_r",
            kind: "routine",
            body: { question: "rename?", escalated: false },
            created_at: "2026-10-07T14:01:00+00:00",
          }),
        ],
        runs: [],
      }),
  });
  renderPage(<Chat />);
  await screen.findByText("Always allowing X"); // Pair Task 26: grants are one row, the command shows when expanded
  await waitFor(() => expect(rows()).toHaveLength(5));
  const order = rows();
  // CLI Chat Task 4: a message row's text starts with its time gutter and marker
  expect(order[0]).toMatch(/^[^A-Za-z]*(AM|PM)?›You: first/);
  expect(order[1]).toMatch(/^Needs you/); // P2e Task 6: the oldest open card docks below
  expect(order[2]).toMatch(/^Always allowing X/);
  expect(order[4]).toMatch(/^[^A-Za-z]*(AM|PM)?●?Orchestrator: .*later/);
  // end CLI Chat Task 4
  expect(screen.queryByText(/rename\?/)).toBeNull();
});

test("a group shows once; Review each expands it in place", async () => {
  const cards = [
    approvalCard({ question_id: "q_1", created_at: "2026-10-07T14:01:00+00:00" }),
    approvalCard({ question_id: "q_2", task_title: "Other", created_at: "2026-10-07T14:02:00+00:00" }),
  ];
  mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () =>
      json({
        cards,
        groups: [
          {
            key: cards[0]!.group,
            title: "2 Planner requests to read code",
            question_ids: ["q_1", "q_2"],
            kind: "read",
            kind_label: "reads code",
            role_label: "Planner",
            repo: "app",
            offer: cards[0]!.offer,
            created_at: cards[1]!.created_at,
          },
        ],
        notices: [],
      }),
  });
  renderPage(<Chat />);
  expect(await screen.findByText("2 Planner requests to read code")).toBeInTheDocument();
  expect(screen.queryAllByRole("button", { name: "Allow" })).toHaveLength(0);
  await userEvent.click(screen.getByRole("button", { name: "Review" })); // Pair Task 26: the row's Review opens the group
  await userEvent.click(screen.getByRole("button", { name: "Review each" }));
  expect(screen.getAllByRole("button", { name: "Allow" })).toHaveLength(2);
  expect(screen.queryByText("2 Planner requests to read code")).toBeNull();
});

test("answered on another surface: the card collapses live", async () => {
  let data: Approvals = one;
  mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () => json(data),
  });
  renderPage(<Chat />);
  await screen.findByRole("button", { name: "Allow" });
  data = {
    ...one,
    cards: [
      approvalCard({
        question_id: "q_1",
        created_at: "2026-10-07T14:02:00+00:00",
        status: "answered",
        outcome: "auto",
        outcome_line: "Auto-allowed by grant: reading code for Planner runs on app",
        offer: null,
      }),
    ],
  };
  act(() =>
    latestSource().emit(
      event({
        id: 30,
        subject_type: "question",
        subject_id: "q_1",
        kind: "question.answered",
        data: { by: "grant", via: "grant" },
      }),
    ),
  );
  expect(
    await screen.findByText(/Auto-allowed by grant: reading code for Planner runs on app/),
  ).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
});

test("a / d answer the docked (OLDEST) pending card, never while typing", async () => {
  const cards = [
    approvalCard({ question_id: "q_old", created_at: "2026-10-07T14:01:00+00:00", group: "a" }),
    approvalCard({ question_id: "q_new", created_at: "2026-10-07T14:03:00+00:00", group: "b" }),
  ];
  const calls = mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () => json({ cards, groups: [], notices: [] }),
    "POST /api/questions/q_new/answer": () => json({}),
    "POST /api/questions/q_old/answer": () => json({}),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  await waitFor(() => expect(screen.getAllByRole("button", { name: "Allow" })).toHaveLength(2));
  const box = screen.getByLabelText("Message to the orchestrator");
  // typing "a" into the box is text, not a shortcut
  await userEvent.type(box, "ad");
  expect(box).toHaveValue("ad");
  // text in the box (focus elsewhere): the shortcuts are off too
  box.blur();
  await userEvent.keyboard("a");
  expect(calls.filter((c) => c.path.includes("/answer"))).toHaveLength(0);
  // Enter still sends
  await userEvent.type(box, "{Enter}");
  await waitFor(() => expect(box).toHaveValue(""));
  expect(calls.find((c) => c.path === "/api/chat")?.body).toEqual({ text: "ad", attachment_ids: [] }); // attachments Task 5
  // empty and not focused: `d` denies the docked, oldest card
  box.blur();
  await userEvent.keyboard("d");
  await waitFor(() => expect(calls.filter((c) => c.path.includes("/answer"))).toHaveLength(1));
  const answered = calls.find((c) => c.path.includes("/answer"))!;
  expect(answered.path).toBe("/api/questions/q_old/answer"); // P2e Task 6: not the newest
  expect(answered.body).toEqual({ answer: { allow: false, message: "Denied by the operator." } });
});

test("a on a group allows all of it", async () => {
  const cards = [
    approvalCard({ question_id: "q_1", created_at: "2026-10-07T14:01:00+00:00" }),
    approvalCard({ question_id: "q_2", created_at: "2026-10-07T14:02:00+00:00" }),
  ];
  const calls = mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () =>
      json({
        cards,
        groups: [
          {
            key: "k",
            title: "2 Planner requests to read code",
            question_ids: ["q_1", "q_2"],
            kind: "read",
            kind_label: "reads code",
            role_label: "Planner",
            repo: "app",
            offer: null,
            created_at: cards[1]!.created_at,
          },
        ],
        notices: [],
      }),
    "POST /api/approvals/answer": () => json({ answered: ["q_1", "q_2"], skipped: [] }),
  });
  renderPage(<Chat />);
  const group = await screen.findByRole("article", { name: "Approval requests" });
  await userEvent.click(within(group).getByRole("button", { name: "Review" })); // Pair Task 26: open the row
  expect(within(group).getByRole("button", { name: "Allow all 2" })).toBeInTheDocument();
  await userEvent.keyboard("a");
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
  expect(calls.find((c) => c.method === "POST")).toMatchObject({
    path: "/api/approvals/answer",
    body: { question_ids: ["q_1", "q_2"], allow: true },
  });
});

// P2e Task 6: the oldest open decision docks above the composer.
// Failure modes written first: the newest docks instead; the counter counts
// answered cards; the docked card also keeps live buttons in the thread
// (two "Allow" buttons for one question); answering the first leaves "of 2".
test("the oldest open decision docks with a counter, and answering it moves the dock on", async () => {
  const older = approvalCard({ question_id: "q_old", task_title: "Older task", created_at: "2026-10-07T14:01:00+00:00" });
  const newer = approvalCard({ question_id: "q_new", task_title: "Newer task", created_at: "2026-10-07T14:02:00+00:00" });
  let cards = [newer, older]; // arrival order must not matter
  mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () => json({ cards, groups: [], notices: [] }),
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  expect(within(dock).getByTestId("dock-count")).toHaveTextContent("1 of 2");
  expect(dock.querySelector('[data-question-id="q_old"]')).not.toBeNull();
  expect(dock.querySelector('[data-question-id="q_new"]')).toBeNull();
  // the docked card has no second copy in the thread; the other keeps its own
  expect(document.querySelectorAll('[data-question-id="q_old"]')).toHaveLength(1);
  expect(screen.getAllByRole("button", { name: "Allow" })).toHaveLength(2);
  cards = [newer, { ...older, status: "answered", outcome: "allowed", outcome_line: "Allowed by you · 14:03", answered_at: "2026-10-07T14:03:00+00:00" }];
  await act(async () => {
    latestSource().emit(
      event({ id: 31, subject_type: "question", subject_id: "q_old", kind: "question.answered", data: { by: "you", via: "dashboard" } }),
    );
  });
  await waitFor(() => expect(screen.getByTestId("dock-count")).toHaveTextContent("1 of 1"));
  expect(screen.getByRole("region", { name: "Needs your answer" }).querySelector('[data-question-id="q_new"]')).not.toBeNull();
});

test("no open decision, no dock", async () => {
  mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }),
  });
  renderPage(<Chat />);
  await screen.findByText("first");
  expect(screen.queryByRole("region", { name: "Needs your answer" })).toBeNull();
});

// P2e Task 6 fix round 1.
// Failure modes written first: the second decision's buttons do nothing (the
// first one's answer state is reused); a failed answer drops the docked card
// or shows no plain error; focus is lost after an answer.
function twoCards() {
  const mk = (id: string, at: string, done: boolean) =>
    approvalCard({
      question_id: id,
      task_title: id,
      group: id,
      created_at: at,
      offer: null,
      ...(done ? { status: "answered", outcome: "allowed", outcome_line: "Allowed by you · 14:05", answered_at: "2026-10-07T14:05:00+00:00" } : {}),
    });
  const answered = new Set<string>();
  const cards = () => [mk("q_new", "2026-10-07T14:02:00+00:00", answered.has("q_new")), mk("q_old", "2026-10-07T14:01:00+00:00", answered.has("q_old"))];
  return { answered, cards };
}

test("answering BOTH docked decisions works: 2 of 2, 1 of 1, then the dock is gone, with focus following", async () => {
  const { answered, cards } = twoCards();
  const calls = mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () => json({ cards: cards(), groups: [], notices: [] }),
    "POST /api/questions/q_old/answer": () => {
      answered.add("q_old");
      return json({});
    },
    "POST /api/questions/q_new/answer": () => {
      answered.add("q_new");
      return json({});
    },
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  expect(within(dock).getByRole("status")).toHaveTextContent("1 of 2");
  await userEvent.click(within(dock).getByRole("button", { name: "Allow" }));
  await waitFor(() => expect(screen.getByTestId("dock-count")).toHaveTextContent("1 of 1"));
  const next = screen.getByRole("region", { name: "Needs your answer" });
  expect(next.querySelector('[data-question-id="q_new"]')).not.toBeNull();
  await waitFor(() => expect(next).toHaveFocus()); // focus moved to the dock region, never a choice button
  await userEvent.click(within(next).getByRole("button", { name: "Allow" })); // must not be stuck busy
  await waitFor(() => expect(screen.queryByTestId("dock-count")).toBeNull());
  expect(screen.getByTestId("decision-dock-empty")).toHaveFocus();
  await userEvent.tab(); // focus leaves: the empty region goes away
  await waitFor(() => expect(screen.queryByTestId("decision-dock-empty")).toBeNull());
  expect(calls.filter((c) => c.path.includes("/answer")).map((c) => c.path)).toEqual([
    "/api/questions/q_old/answer",
    "/api/questions/q_new/answer",
  ]);
});

test("a failed answer keeps the docked card and shows the plain error", async () => {
  const { cards } = twoCards();
  mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () => json({ cards: cards(), groups: [], notices: [] }),
    "POST /api/questions/q_old/answer": () => json({ detail: "Already answered elsewhere." }, 409),
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  await userEvent.click(within(dock).getByRole("button", { name: "Allow" }));
  expect(await within(dock).findByRole("alert")).toHaveTextContent("Already answered elsewhere.");
  expect(dock.querySelector('[data-question-id="q_old"]')).not.toBeNull();
  expect(screen.getByTestId("dock-count")).toHaveTextContent("1 of 2");
});

// Fix round 2: focus moves only after an answer given in this dock, and only
// to the dock region.
test("a decision answered elsewhere does not pull focus out of the composer", async () => {
  const { answered, cards } = twoCards();
  mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () => json({ cards: cards(), groups: [], notices: [] }),
  });
  renderPage(<Chat />);
  await screen.findByRole("region", { name: "Needs your answer" });
  const box = screen.getByLabelText("Message to the orchestrator");
  await userEvent.click(box);
  expect(box).toHaveFocus();
  answered.add("q_old"); // answered on Telegram
  await act(async () => {
    latestSource().emit(
      event({ id: 41, subject_type: "question", subject_id: "q_old", kind: "question.answered", data: { by: "you", via: "telegram" } }),
    );
  });
  await waitFor(() => expect(screen.getByTestId("dock-count")).toHaveTextContent("1 of 1"));
  expect(box).toHaveFocus();
  answered.add("q_new");
  await act(async () => {
    latestSource().emit(
      event({ id: 42, subject_type: "question", subject_id: "q_new", kind: "question.answered", data: { by: "you", via: "telegram" } }),
    );
  });
  await waitFor(() => expect(screen.queryByTestId("dock-count")).toBeNull());
  expect(box).toHaveFocus();
  expect(screen.queryByTestId("decision-dock-empty")).toBeNull();
});

test("after answering a group, focus lands on the dock region, never on Allow all", async () => {
  const mk = (id: string, at: string) => approvalCard({ question_id: id, group: "g", created_at: at, offer: null });
  let done = false;
  const members = [mk("q_1", "2026-10-07T14:01:00+00:00"), mk("q_2", "2026-10-07T14:02:00+00:00")];
  const other = approvalCard({ question_id: "q_3", group: "h", created_at: "2026-10-07T14:03:00+00:00", offer: null });
  mockApi({
    "GET /api/conversation": () => json(page),
    "GET /api/approvals": () =>
      json({
        cards: done ? [...members.map((c) => ({ ...c, status: "answered", outcome: "allowed", outcome_line: "Allowed by you · 14:05" })), other] : [...members, other],
        groups: done
          ? []
          : [{ key: "g", title: "2 Planner requests", question_ids: ["q_1", "q_2"], kind: "read", kind_label: "reads code", role_label: "Planner", repo: "app", offer: null, created_at: "2026-10-07T14:02:00+00:00" }],
        notices: [],
      }),
    "POST /api/approvals/answer": () => {
      done = true;
      return json({});
    },
  });
  renderPage(<Chat />);
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  await userEvent.click(within(dock).getByRole("button", { name: "Review" })); // Pair Task 26: open the row
  await userEvent.click(within(dock).getByRole("button", { name: /Allow all 2/ }));
  await waitFor(() => expect(screen.getByTestId("dock-count")).toHaveTextContent("1 of 1"));
  const next = screen.getByRole("region", { name: "Needs your answer" });
  await waitFor(() => expect(next).toHaveFocus());
  expect(document.activeElement?.tagName).not.toBe("BUTTON");
});

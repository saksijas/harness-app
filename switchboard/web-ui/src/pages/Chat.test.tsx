import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { event, message } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Chat } from "./Chat";

const page = {
  messages: [
    message({ id: "m_1", text: "what is running?" }),
    message({ id: "m_2", direction: "orch_to_user", channel: "telegram", text: "Two runs." }),
  ],
  next_before: null,
  orchestrator_on: true,
};

test("history, sending, and replies arriving live", async () => {
  let replies = page.messages;
  const calls = mockApi({
    "GET /api/conversation": () => json({ ...page, messages: replies }),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  expect(await screen.findByText("Two runs.")).toBeInTheDocument();
  const box = screen.getByLabelText("Message to the orchestrator");
  expect(box).toHaveAttribute("maxLength", "32000"); // the API's cap
  await userEvent.type(box, "start the changelog task{Control>}{Enter}{/Control}");
  await waitFor(() => expect(box).toHaveValue(""));
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({
    text: "start the changelog task",
    attachment_ids: [], // attachments Task 5
  });
  act(() =>
    latestSource().emit(
      event({
        id: 20,
        at: new Date().toISOString(),
        subject_type: "orchestrator",
        subject_id: "orchestrator",
        kind: "orchestrator.tool",
        data: { tool: "start_run", summary: "task_id=t_2", ok: true },
      }),
    ),
  );
  // repolish Task 20: the "Working: <tool>" line became the working indicator
  expect(await screen.findByRole("button", { name: /Working… 1 step/ })).toBeInTheDocument();
  replies = [...page.messages, message({ id: "m_3", direction: "orch_to_user", text: "Started." })];
  act(() =>
    latestSource().emit(
      event({
        id: 21,
        at: new Date().toISOString(),
        subject_type: "message",
        subject_id: "m_3",
        kind: "message.recorded",
        data: { direction: "orch_to_user", channel: "web" },
      }),
    ),
  );
  expect(await screen.findByText("Started.")).toBeInTheDocument();
  expect(screen.queryByText(/Working:/)).toBeNull();
  // The reply tool's own event arrives after the reply: it must not bring
  // back "Working: reply_to_user ..." under the answer.
  act(() =>
    latestSource().emit(
      event({
        id: 22,
        subject_type: "orchestrator",
        subject_id: "orchestrator",
        kind: "orchestrator.tool",
        data: { tool: "reply_to_user", summary: "text=Started.", ok: true },
      }),
    ),
  );
  expect(screen.queryByText(/Working:/)).toBeNull();
});

test("with the orchestrator off the composer is disabled", async () => {
  mockApi({ "GET /api/conversation": () => json({ ...page, orchestrator_on: false }) });
  renderPage(<Chat />);
  expect(await screen.findByText(/The orchestrator is off/)).toBeInTheDocument();
  expect(screen.getByLabelText("Message to the orchestrator")).toBeDisabled();
});

test("messages are shown as text, mine and the orchestrator's apart", async () => {
  mockApi({
    "GET /api/conversation": () =>
      json({
        ...page,
        messages: [
          message({ id: "m_1", text: "<b>bold?</b>" }),
          message({ id: "m_2", direction: "orch_to_user", text: "<img src=x onerror=alert(1)>" }),
        ],
      }),
  });
  renderPage(<Chat />);
  const mine = await screen.findByText("<b>bold?</b>");
  expect(mine.closest("li")).toHaveClass("mine");
  const theirs = screen.getByText("<img src=x onerror=alert(1)>");
  expect(theirs.closest("li")).toHaveClass("theirs");
  expect(document.querySelector("img")).toBeNull();
});

test("Load older prepends the previous page", async () => {
  const calls = mockApi({
    "GET /api/conversation": (_body, url) =>
      url.searchParams.get("before") === "m_2"
        ? json({ ...page, messages: [message({ id: "m_0", text: "much earlier" })], next_before: null })
        : json({ ...page, next_before: "m_2" }),
  });
  renderPage(<Chat />);
  await userEvent.click(await screen.findByRole("button", { name: "Load older" }));
  expect(await screen.findByText("much earlier")).toBeInTheDocument();
  expect(calls.some((c) => c.path.includes("before=m_2"))).toBe(true);
  expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
});

test("a refused message keeps the text and shows the reason", async () => {
  mockApi({
    "GET /api/conversation": () => json(page),
    "POST /api/chat": () => json({ detail: "the orchestrator is off" }, 409),
  });
  renderPage(<Chat />);
  const box = await screen.findByLabelText("Message to the orchestrator");
  await userEvent.type(box, "hello");
  await userEvent.click(screen.getByRole("button", { name: "Send" }));
  // The message stays in the thread as "Not sent", with the reason and Retry.
  expect(await screen.findByRole("alert")).toHaveTextContent("the orchestrator is off");
  const list = screen.getByRole("list", { name: "Conversation" });
  expect(within(list).getByText("hello")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  expect(box).toHaveValue("");
});

test("Load older keeps the boundary message when new ones arrive", async () => {
  const m = (n: number) => message({ id: `m_${n}`, text: `msg ${n}` });
  let head = { messages: [m(3), m(4)], next_before: "m_3" as string | null, orchestrator_on: true };
  mockApi({
    "GET /api/conversation": (_body, url) =>
      url.searchParams.get("before") === "m_3"
        ? json({ messages: [m(1), m(2)], next_before: null, orchestrator_on: true })
        : json(head),
  });
  renderPage(<Chat />);
  await userEvent.click(await screen.findByRole("button", { name: "Load older" }));
  expect(await screen.findByText("msg 1")).toBeInTheDocument();
  // A new message shifts the latest page by one: msg 3 leaves it.
  head = { messages: [m(4), m(5)], next_before: "m_4", orchestrator_on: true };
  act(() =>
    latestSource().emit(
      event({ id: 50, subject_type: "message", subject_id: "m_5", kind: "message.recorded", data: {} }),
    ),
  );
  expect(await screen.findByText("msg 5")).toBeInTheDocument();
  const list = screen.getByRole("list", { name: "Conversation" });
  expect(Array.from(list.querySelectorAll(".msg-text")).map((p) => p.textContent)).toEqual([
    "msg 1",
    "msg 2",
    "msg 3",
    "msg 4",
    "msg 5",
  ]);
});

test("a message shows at once and the composer stays usable while it is sent", async () => {
  let release: () => void = () => {};
  const calls = mockApi({
    "GET /api/conversation": () => json(page),
    "POST /api/chat": () =>
      new Promise<Response>((resolve) => {
        release = () => resolve(json({ status: "queued" }, 202));
      }),
  });
  renderPage(<Chat />);
  const box = await screen.findByLabelText("Message to the orchestrator");
  await userEvent.type(box, "first{Enter}");
  // Shown at once, marked as sending; the box is empty and still enabled.
  const list = screen.getByRole("list", { name: "Conversation" });
  expect(within(list).getByText("first")).toBeInTheDocument();
  expect(within(list).getByText("Sending…")).toBeInTheDocument();
  expect(box).toBeEnabled();
  expect(box).toHaveValue("");
  await userEvent.type(box, "second{Enter}");
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(2));
  expect(within(list).getAllByText("Sending…")).toHaveLength(2);
  act(() => release());
});

// Operator 2026-10-06: Enter sends, Shift+Enter is a new line, and Enter while
// an IME is composing (e.g. Japanese input) never sends half a word.
test("Enter sends, Shift+Enter adds a line, IME Enter does not send", async () => {
  const calls = mockApi({
    "GET /api/conversation": () => json(page),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  const box = await screen.findByLabelText("Message to the orchestrator");
  await userEvent.type(box, "line one{Shift>}{Enter}{/Shift}line two");
  expect(box).toHaveValue("line one\nline two");
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  box.dispatchEvent(
    new KeyboardEvent("keydown", { key: "Enter", bubbles: true, isComposing: true }),
  );
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  await userEvent.type(box, "{Enter}");
  await waitFor(() => expect(box).toHaveValue(""));
  expect(calls.find((c) => c.method === "POST")?.body).toEqual({
    text: "line one\nline two",
    attachment_ids: [], // attachments Task 5
  });
});

// repolish Task 18: a notice is a centred pill, never an orchestrator bubble.
test("a notice between two replies is one note, not a bubble, and its markup stays text", async () => {
  mockApi({
    "GET /api/conversation": () =>
      json({
        ...page,
        messages: [
          message({ id: "m_1", direction: "orch_to_user", text: "First reply." }),
          message({
            id: "m_2",
            direction: "orch_to_user",
            kind: "notice",
            text: 'Account claude-a needs a login <img src=x onerror="alert(1)">',
          }),
          message({ id: "m_3", direction: "orch_to_user", text: "Second reply." }),
        ],
      }),
  });
  renderPage(<Chat />);
  const note = await screen.findByRole("note");
  expect(screen.getAllByRole("note")).toHaveLength(1);
  expect(note).toHaveTextContent("needs a login");
  expect(note.closest("li")).not.toHaveClass("theirs");
  expect(document.querySelectorAll("li.msg.theirs")).toHaveLength(2);
  expect(document.querySelector("img")).toBeNull();
  // the two replies are not grouped across the notice
  expect(document.querySelectorAll("li.msg.theirs.first")).toHaveLength(2);
});
// end repolish Task 18

// repolish Task 20
test("the typing bubble shows on send, becomes Working, then Worked for", async () => {
  let replies = page.messages;
  mockApi({
    "GET /api/conversation": () => json({ ...page, messages: replies }),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  await screen.findByText("Two runs.");
  expect(screen.queryByLabelText("The orchestrator is typing")).toBeNull();
  await userEvent.type(
    screen.getByLabelText("Message to the orchestrator"),
    "start it{Control>}{Enter}{/Control}",
  );
  expect(screen.getByLabelText("The orchestrator is typing")).toBeInTheDocument();
  act(() =>
    latestSource().emit(
      event({
        id: 30,
        at: new Date().toISOString(),
        subject_type: "orchestrator",
        subject_id: "orchestrator",
        kind: "orchestrator.tool",
        data: { tool: "start_run", summary: "task_id=t_2", ok: true },
      }),
    ),
  );
  const head = await screen.findByRole("button", { name: /Working… 1 step/ });
  await userEvent.click(head);
  expect(screen.getByText("Started a task")).toBeInTheDocument(); // ruling C19
  expect(screen.queryByText(/start_run|t_2/)).toBeNull();
  // repolish final fix: the operator's own copy is listed with the reply (B-I2)
  replies = [
    ...page.messages,
    message({ id: "m_mine", text: "start it", created_at: page.messages[0]!.created_at }),
    message({ id: "m_9", direction: "orch_to_user", text: "Started." }),
  ];
  act(() =>
    latestSource().emit(
      event({
        id: 31,
        at: new Date().toISOString(),
        subject_type: "message",
        subject_id: "m_9",
        kind: "message.recorded",
        data: { direction: "orch_to_user", channel: "web" },
      }),
    ),
  );
  expect(await screen.findByRole("button", { name: /Worked for \d+s/ })).toBeInTheDocument();
});
// end repolish Task 20

// repolish Task 20 fix round 1
test("a refetch showing a newer reply ends the turn (no live event needed)", async () => {
  let replies = page.messages;
  mockApi({
    "GET /api/conversation": () => json({ ...page, messages: replies }),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  await screen.findByText("Two runs.");
  await userEvent.type(
    screen.getByLabelText("Message to the orchestrator"),
    "start it{Control>}{Enter}{/Control}",
  );
  act(() =>
    latestSource().emit(
      event({
        id: 40,
        at: new Date().toISOString(),
        subject_type: "orchestrator",
        subject_id: "orchestrator",
        kind: "orchestrator.tool",
        data: { tool: "start_run", summary: "task_id=t_2", ok: true },
      }),
    ),
  );
  await screen.findByRole("button", { name: /Working… 1 step/ });
  replies = [
    ...page.messages,
    message({ id: "m_mine", text: "start it", created_at: new Date().toISOString() }), // repolish final fix (B-I2)
    message({
      id: "m_9",
      direction: "orch_to_user",
      text: "Started.",
      created_at: new Date(Date.now() + 1000).toISOString(),
    }),
  ];
  // the stream missed the reply's message.recorded; a later message event refetches
  act(() =>
    latestSource().emit(
      event({
        id: 41,
        subject_type: "message",
        subject_id: "m_8",
        kind: "message.recorded",
        data: { direction: "user_to_orch", channel: "web" },
      }),
    ),
  );
  expect(await screen.findByRole("button", { name: /Worked for \d+s/ })).toBeInTheDocument();
});

const SERVER_NOW = () => Date.now();

async function sendStartIt() {
  await userEvent.type(
    screen.getByLabelText("Message to the orchestrator"),
    "start it{Control>}{Enter}{/Control}",
  );
}

function toolEvent(id: number, at = "2020-01-01T00:00:00Z") {
  return event({
    id,
    at, // deliberately unrelated to any clock: only the id may matter
    subject_type: "orchestrator",
    subject_id: "orchestrator",
    kind: "orchestrator.tool",
    data: { tool: "start_run", summary: "task_id=t_2", ok: true },
  });
}

test("events at or below the id seen at send time are not this turn's steps", async () => {
  mockApi({
    "GET /api/conversation": () => json(page),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  await screen.findByText("Two runs.");
  act(() => latestSource().emit(toolEvent(60))); // before the send: raises the mark
  await sendStartIt();
  act(() => latestSource().emit(toolEvent(55))); // late, older than the mark
  expect(screen.getByLabelText("The orchestrator is typing")).toBeInTheDocument();
  act(() => latestSource().emit(toolEvent(61)));
  expect(await screen.findByRole("button", { name: /Working… 1 step/ })).toBeInTheDocument();
});

test("a reply older than the operator's own message does not end the turn", async () => {
  const server = SERVER_NOW();
  let replies = page.messages;
  mockApi({
    "GET /api/conversation": () => json({ ...page, messages: replies }),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  await screen.findByText("Two runs.");
  await sendStartIt();
  replies = [
    ...page.messages,
    message({ id: "m_mine", text: "start it", created_at: new Date(server).toISOString() }),
    message({
      id: "m_late",
      direction: "orch_to_user",
      text: "Old news.",
      created_at: new Date(server - 10_000).toISOString(),
    }),
  ];
  act(() => latestSource().emit(toolEvent(70)));
  act(() =>
    latestSource().emit(
      event({
        id: 71,
        subject_type: "message",
        subject_id: "m_mine",
        kind: "message.recorded",
        data: { direction: "user_to_orch", channel: "web" },
      }),
    ),
  );
  await screen.findByText("Old news.");
  expect(screen.queryByRole("button", { name: /Worked for/ })).toBeNull();
  expect(screen.getByRole("button", { name: /Working… 1 step/ })).toBeInTheDocument();
});

test.each([
  ["ahead", 5 * 60_000],
  ["behind", -5 * 60_000],
])("a browser clock 5 minutes %s of the server still works", async (_name, skew) => {
  const realNow = Date.now.bind(Date);
  const server = realNow();
  vi.spyOn(Date, "now").mockImplementation(() => realNow() + skew);
  try {
    let replies = page.messages;
    mockApi({
      "GET /api/conversation": () => json({ ...page, messages: replies }),
      "POST /api/chat": () => json({ status: "queued" }, 202),
    });
    renderPage(<Chat />);
    await screen.findByText("Two runs.");
    await sendStartIt();
    act(() => latestSource().emit(toolEvent(80)));
    expect(await screen.findByRole("button", { name: /Working… 1 step/ })).toBeInTheDocument();
    replies = [
      ...page.messages,
      message({ id: "m_mine", text: "start it", created_at: new Date(server).toISOString() }),
      message({
        id: "m_done",
        direction: "orch_to_user",
        text: "Started.",
        created_at: new Date(server + 7_000).toISOString(),
      }),
    ];
    act(() =>
      latestSource().emit(
        event({
          id: 81,
          subject_type: "message",
          subject_id: "m_mine",
          kind: "message.recorded",
          data: { direction: "user_to_orch", channel: "web" },
        }),
      ),
    );
    // seconds come from the server's two timestamps, not the browser clock
    expect(await screen.findByRole("button", { name: "Worked for 7s" })).toBeInTheDocument();
  } finally {
    vi.restoreAllMocks();
  }
});
// end repolish Task 20 fix round 1

// repolish final fix (B-I2): notices are not replies.
// Failure modes: a notice mid-turn ends the turn ("Worked for") and later
// steps are dropped; a reply is taken before the operator's own server copy
// is known (any orchestrator message ends the turn, "Worked for 0s"); the
// screen-reader announcement reads a notice as "Orchestrator: …".
function messageEvent(id: number, subject: string, direction: "orch_to_user" | "user_to_orch") {
  return event({
    id,
    subject_type: "message",
    subject_id: subject,
    kind: "message.recorded",
    data: { direction, channel: "web" },
  });
}

test("a notice mid-turn does not end the turn, and later steps still count", async () => {
  const server = SERVER_NOW();
  let replies = page.messages;
  mockApi({
    "GET /api/conversation": () => json({ ...page, messages: replies }),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  await screen.findByText("Two runs.");
  await sendStartIt();
  act(() => latestSource().emit(toolEvent(80)));
  replies = [
    ...page.messages,
    message({ id: "m_mine", text: "start it", created_at: new Date(server).toISOString() }),
    message({
      id: "m_note",
      direction: "orch_to_user",
      kind: "notice",
      text: "Account claude-a needs a login",
      created_at: new Date(server + 1000).toISOString(),
    }),
  ];
  act(() => latestSource().emit(messageEvent(81, "m_note", "orch_to_user")));
  await screen.findByRole("note");
  expect(screen.queryByRole("button", { name: /Worked for/ })).toBeNull();
  act(() => latestSource().emit(toolEvent(82)));
  expect(await screen.findByRole("button", { name: /Working… 2 steps/ })).toBeInTheDocument();
  // the notice is not announced as the orchestrator's reply
  expect(document.querySelector('.sr-only[aria-live="polite"]')?.textContent ?? "").not.toMatch(/needs a login/);
});

test("before the operator's own copy is listed, a new orchestrator message does not end the turn", async () => {
  const server = SERVER_NOW();
  let replies = page.messages;
  mockApi({
    "GET /api/conversation": () => json({ ...page, messages: replies }),
    "POST /api/chat": () => json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  await screen.findByText("Two runs.");
  await sendStartIt();
  act(() => latestSource().emit(toolEvent(90)));
  // an orchestrator message arrives before the operator's own copy is listed
  replies = [
    ...page.messages,
    message({ id: "m_other", direction: "orch_to_user", text: "Run finished.", created_at: new Date(server).toISOString() }),
  ];
  act(() => latestSource().emit(messageEvent(91, "m_other", "orch_to_user")));
  await screen.findByText("Run finished.");
  expect(screen.queryByRole("button", { name: /Worked for/ })).toBeNull();
  expect(screen.getByRole("button", { name: /Working… 1 step/ })).toBeInTheDocument();
  // the copy arrives with the real reply: now the turn ends
  replies = [
    ...replies,
    message({ id: "m_mine", text: "start it", created_at: new Date(server + 500).toISOString() }),
    message({ id: "m_9", direction: "orch_to_user", text: "Started.", created_at: new Date(server + 2000).toISOString() }),
  ];
  act(() => latestSource().emit(messageEvent(92, "m_9", "orch_to_user")));
  expect(await screen.findByRole("button", { name: /Worked for 2s/ })).toBeInTheDocument();
});
// end repolish final fix

// P2e final fix: a failed refetch kept nothing; the conversation stays with a notice above it.
test("a failed refetch keeps the conversation on screen under an error notice with Retry", async () => {
  let fail = false;
  mockApi({ "GET /api/conversation": () => (fail ? json({ detail: "boom" }, 500) : json(page)) });
  const { client } = renderPage(<Chat />);
  expect(await screen.findByText("Two runs.")).toBeInTheDocument();
  fail = true;
  await act(async () => {
    await client.refetchQueries();
  });
  expect(await screen.findByRole("button", { name: /Retry/ })).toBeInTheDocument();
  expect(screen.getByText("Two runs.")).toBeInTheDocument();
  expect(screen.getByLabelText("Message to the orchestrator")).toBeInTheDocument();
});

// The friendlier chat, through the page. Failure modes written down first:
// 1. a hostile message (script, javascript: link, raw HTML, an image with an
//    event handler) becomes live markup, or a link opens without
//    rel=noopener noreferrer;
// 2. a sent message waits for the server before it shows, shows twice once
//    the server has it, or is lost when the send fails (no Retry);
// 3. the chat opens at the oldest message, or at the bottom although there
//    are unread replies, or shows an unread divider on a first visit;
// 4. a new reply drags a reader who scrolled up, or "Latest" never appears;
// 5. a long older reply is not folded, the newest one is, or folding cannot
//    be undone;
// 6. an old day is not collapsed, or cannot be opened again;
// 7. search finds text only in the open days, or a result does not open its
//    day and bring the message into view;
// 8. every bubble repeats its time, or the raw channel name ("api", "web")
//    shows (CLI Chat Task 4: the time sits on a group's first row).
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { SEEN_KEY } from "../lib/chatSeen";
import { clock } from "../lib/chatTime";
import { event, message } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Chat } from "./Chat";
import { ChatPage } from "./ChatPage"; // CLI Chat Task 3: the search toggle is in its top bar

const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();
const days = (n: number) => ago(n * 24 * 60);

function conv(messages: ReturnType<typeof message>[]) {
  return { messages, next_before: null, orchestrator_on: true };
}

const scrollers = new WeakMap<Element, number>();
let scrollIntoView: ReturnType<typeof vi.fn>;

beforeEach(() => {
  // Midday, local time: `ago(30)` never crosses midnight into a new day group
  // (only Date is faked; timers and waitFor stay real).
  vi.useFakeTimers({ toFake: ["Date"], shouldAdvanceTime: true });
  vi.setSystemTime(new Date(2026, 9, 20, 12, 0, 0));
  window.localStorage.clear();
  scrollIntoView = vi.fn();
  Element.prototype.scrollIntoView = scrollIntoView as unknown as Element["scrollIntoView"];
  // jsdom has no layout: a 1000 px thread in a 300 px view, scrollTop kept.
  vi.spyOn(Element.prototype, "scrollHeight", "get").mockImplementation(() => 1000);
  vi.spyOn(Element.prototype, "clientHeight", "get").mockImplementation(() => 300);
  Object.defineProperty(Element.prototype, "scrollTop", {
    configurable: true,
    get() {
      return scrollers.get(this) ?? 0;
    },
    set(value: number) {
      scrollers.set(this, value);
    },
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  // biome-ignore lint/performance/noDelete: removes the test's own override
  delete (Element.prototype as unknown as Record<string, unknown>).scrollTop;
});

const scroller = () => document.querySelector<HTMLElement>(".chat-scroll")!;

test("a hostile reply renders inert: no script, no handler, no javascript: link", async () => {
  const hostile = [
    "<script>window.pwned = 1</script>",
    "<img src=x onerror=alert(1)>",
    "[click](javascript:alert(1)) and [data](data:text/html,<b>x</b>)",
    "[fine](https://example.com/page) and **bold** and `code`",
    "<a href=\"https://evil.example\" onclick=\"alert(1)\">raw html link</a>",
  ].join("\n\n");
  mockApi({
    "GET /api/conversation": () =>
      json(
        conv([
          message({ id: "m_1", text: "**not bold** <script>x</script>", created_at: ago(5) }),
          message({ id: "m_2", direction: "orch_to_user", text: hostile, created_at: ago(4) }),
        ]),
      ),
  });
  renderPage(<Chat />);
  await screen.findByText(/raw html link/);
  const list = screen.getByRole("list", { name: "Conversation" });
  expect(list.querySelector("script, img, iframe, style")).toBeNull();
  expect(list.querySelector("[onerror], [onclick]")).toBeNull();
  // The raw HTML is visible text, not markup.
  expect(within(list).getByText(/<script>window.pwned = 1<\/script>/)).toBeInTheDocument();
  expect(within(list).getByText(/<img src=x onerror=alert\(1\)>/)).toBeInTheDocument();
  // Only https links become anchors, and they cannot reach window.opener.
  const anchors = Array.from(list.querySelectorAll("a"));
  expect(anchors.map((a) => a.getAttribute("href"))).toEqual(["https://example.com/page"]);
  const rel = anchors[0]!.getAttribute("rel")!.split(" ");
  expect(rel).toContain("noopener");
  expect(rel).toContain("noreferrer");
  expect(anchors[0]).toHaveAttribute("target", "_blank");
  expect(within(list).getByText("[click](javascript:alert(1))", { exact: false })).toBeInTheDocument();
  // Light Markdown works for the orchestrator; your own message stays plain text.
  expect(list.querySelector("strong")?.textContent).toBe("bold");
  expect(within(list).getByText("**not bold** <script>x</script>")).toBeInTheDocument();
});

test("a sent message shows at once, and once only when the server has it", async () => {
  let recorded = false;
  let release: () => void = () => {};
  mockApi({
    "GET /api/conversation": () =>
      json(
        conv(
          recorded
            ? [message({ id: "m_9", text: "start the task", created_at: ago(0) })]
            : [message({ id: "m_1", text: "earlier", created_at: ago(30) })],
        ),
      ),
    "POST /api/chat": () =>
      new Promise<Response>((resolve) => {
        release = () => {
          recorded = true;
          resolve(json({ status: "queued" }, 202));
        };
      }),
  });
  renderPage(<Chat />);
  const box = await screen.findByLabelText("Message to the orchestrator");
  await userEvent.type(box, "start the task{Enter}");
  const list = screen.getByRole("list", { name: "Conversation" });
  expect(within(list).getAllByText("start the task")).toHaveLength(1);
  expect(within(list).getByText("Sending…")).toBeInTheDocument();
  act(() => release());
  await waitFor(() => expect(within(list).queryByText("Sending…")).toBeNull());
  expect(within(list).getAllByText("start the task")).toHaveLength(1);
});

test("a failed send stays with its text, and Retry sends it again", async () => {
  let fail = true;
  const calls = mockApi({
    "GET /api/conversation": () => json(conv([message({ id: "m_1", text: "earlier", created_at: ago(30) })])),
    "POST /api/chat": () =>
      fail ? json({ detail: "the orchestrator is busy" }, 503) : json({ status: "queued" }, 202),
  });
  renderPage(<Chat />);
  const box = await screen.findByLabelText("Message to the orchestrator");
  await userEvent.type(box, "keep this safe{Enter}");
  expect(await screen.findByRole("alert")).toHaveTextContent("Not sent");
  expect(screen.getByRole("alert")).toHaveTextContent("busy");
  const list = screen.getByRole("list", { name: "Conversation" });
  expect(within(list).getByText("keep this safe")).toBeInTheDocument();
  fail = false;
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  const posts = calls.filter((c) => c.method === "POST");
  // attachments Task 5: every send names its files (none here)
  const sent = { text: "keep this safe", attachment_ids: [] };
  expect(posts.map((c) => c.body)).toEqual([sent, sent]);
  expect(within(list).getAllByText("keep this safe")).toHaveLength(1);
});

test("a failed send can be discarded", async () => {
  mockApi({
    "GET /api/conversation": () => json(conv([message({ id: "m_1", text: "earlier", created_at: ago(30) })])),
    "POST /api/chat": () => json({ detail: "no" }, 500),
  });
  renderPage(<Chat />);
  await userEvent.type(await screen.findByLabelText("Message to the orchestrator"), "oops{Enter}");
  await userEvent.click(await screen.findByRole("button", { name: "Discard" }));
  expect(screen.queryByText("oops")).toBeNull();
});

test("the chat opens at the newest message when nothing is unread", async () => {
  mockApi({
    "GET /api/conversation": () =>
      json(
        conv([
          message({ id: "m_1", text: "one", created_at: ago(30) }),
          message({ id: "m_2", direction: "orch_to_user", text: "two", created_at: ago(29) }),
        ]),
      ),
  });
  renderPage(<Chat />);
  await screen.findByText("two");
  expect(scroller().scrollTop).toBe(1000); // the end
  expect(screen.queryByText(/ new$/)).toBeNull(); // no unread divider on a first visit
  expect(scrollIntoView).not.toHaveBeenCalled();
});

test("with unread replies the chat opens at the unread divider, not the bottom", async () => {
  window.localStorage.setItem(SEEN_KEY, String(Date.parse(ago(60))));
  mockApi({
    "GET /api/conversation": () =>
      json(
        conv([
          message({ id: "m_1", direction: "orch_to_user", text: "seen reply", created_at: ago(90) }),
          message({ id: "m_2", text: "my question", created_at: ago(40) }),
          message({ id: "m_3", direction: "orch_to_user", text: "unread one", created_at: ago(30) }),
          message({ id: "m_4", direction: "orch_to_user", text: "unread two", created_at: ago(29) }),
        ]),
      ),
  });
  renderPage(<Chat />);
  const divider = await screen.findByText("2 new");
  expect(divider.tagName).toBe("LI");
  await waitFor(() => expect(scrollIntoView).toHaveBeenCalled());
  expect(scrollIntoView.mock.contexts[0]).toBe(divider);
  expect(scroller().scrollTop).toBe(0); // not dragged to the bottom
  // The divider sits right before the first unread reply.
  expect(divider.nextElementSibling).toHaveTextContent("unread one");
});

test("scrolled up, a new reply does not move the view; Latest brings it back", async () => {
  let messages = [
    message({ id: "m_1", text: "one", created_at: ago(30) }),
    message({ id: "m_2", direction: "orch_to_user", text: "two", created_at: ago(29) }),
  ];
  mockApi({ "GET /api/conversation": () => json(conv(messages)) });
  renderPage(<Chat />);
  await screen.findByText("two");
  expect(screen.queryByRole("button", { name: /Latest/ })).toBeNull();
  // The reader scrolls up.
  scrollers.set(scroller(), 100);
  fireEvent.scroll(scroller());
  expect(await screen.findByRole("button", { name: /Latest/ })).toBeInTheDocument();
  messages = [...messages, message({ id: "m_3", direction: "orch_to_user", text: "three", created_at: ago(0) })];
  act(() =>
    latestSource().emit(
      event({ id: 70, subject_type: "message", subject_id: "m_3", kind: "message.recorded", data: {} }),
    ),
  );
  expect(await screen.findByText("three")).toBeInTheDocument();
  expect(scroller().scrollTop).toBe(100); // not moved
  const latest = screen.getByRole("button", { name: /Latest/ });
  expect(latest).toHaveAccessibleName("Latest · 1 new");
  // The button floats in the centred column and carries the unread count.
  expect(latest.parentElement).toHaveClass("jump-wrap");
  expect(latest.querySelector(".jump-count")).toHaveTextContent("1");
  messages = [...messages, message({ id: "m_4", direction: "orch_to_user", text: "four", created_at: ago(0) })];
  act(() =>
    latestSource().emit(
      event({ id: 71, subject_type: "message", subject_id: "m_4", kind: "message.recorded", data: {} }),
    ),
  );
  expect(await screen.findByText("four")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Latest/ })).toHaveAccessibleName("Latest · 2 new");
  expect(screen.getByRole("button", { name: /Latest/ }).querySelector(".jump-count")).toHaveTextContent("2");
  await userEvent.click(screen.getByRole("button", { name: /Latest/ }));
  expect(scroller().scrollTop).toBe(1000);
  expect(screen.queryByRole("button", { name: /Latest/ })).toBeNull(); // back at the bottom: count resets
});

test("at the bottom, a new reply keeps the view pinned to the end", async () => {
  let messages = [message({ id: "m_1", text: "one", created_at: ago(30) })];
  mockApi({ "GET /api/conversation": () => json(conv(messages)) });
  renderPage(<Chat />);
  await screen.findByText("one");
  scrollers.set(scroller(), 0); // pretend something moved it; it is "at the end" by measure
  scrollers.set(scroller(), 900); // within 80 px of the end
  fireEvent.scroll(scroller());
  messages = [...messages, message({ id: "m_2", direction: "orch_to_user", text: "two", created_at: ago(0) })];
  act(() =>
    latestSource().emit(
      event({ id: 71, subject_type: "message", subject_id: "m_2", kind: "message.recorded", data: {} }),
    ),
  );
  await screen.findByText("two");
  expect(scroller().scrollTop).toBe(1000);
});

test("older long replies fold; the newest reply does not; folding can be undone", async () => {
  const long = Array.from({ length: 30 }, (_, i) => `row ${i}`).join("\n");
  mockApi({
    "GET /api/conversation": () =>
      json(
        conv([
          message({ id: "m_1", direction: "orch_to_user", text: `old\n${long}`, created_at: ago(60) }),
          message({ id: "m_2", text: "thanks", created_at: ago(50) }),
          message({ id: "m_3", direction: "orch_to_user", text: `new\n${long}`, created_at: ago(40) }),
        ]),
      ),
  });
  renderPage(<Chat />);
  await screen.findByText("thanks");
  const buttons = screen.getAllByRole("button", { name: "Show more" });
  expect(buttons).toHaveLength(1); // only the older reply
  expect(buttons[0]).toHaveAttribute("aria-expanded", "false");
  const olderText = buttons[0]!.closest("li")!.querySelector(".msg-text")!;
  expect(olderText).toHaveClass("folded");
  await userEvent.click(buttons[0]!);
  expect(olderText).not.toHaveClass("folded");
  expect(screen.getByRole("button", { name: "Show less" })).toHaveAttribute("aria-expanded", "true");
  await userEvent.click(screen.getByRole("button", { name: "Show less" }));
  expect(olderText).toHaveClass("folded");
  const newest = screen.getByText(/^new/, { selector: ".msg-text .markdown p span, .msg-text .markdown p" });
  expect(newest.closest(".msg-text")).not.toHaveClass("folded");
});

test("old days collapse; today and the latest day stay open; a tap opens a day", async () => {
  mockApi({
    "GET /api/conversation": () =>
      json(
        conv([
          message({ id: "m_1", text: "ancient question", created_at: days(5) }),
          message({ id: "m_2", direction: "orch_to_user", text: "ancient answer", created_at: days(5) }),
          message({ id: "m_3", text: "today question", created_at: ago(20) }),
        ]),
      ),
  });
  renderPage(<Chat />);
  await screen.findByText("today question");
  expect(screen.queryByText("ancient question")).toBeNull();
  const header = screen.getByRole("button", { name: /2 messages/ });
  expect(header).toHaveAttribute("aria-expanded", "false");
  await userEvent.click(header);
  expect(await screen.findByText("ancient question")).toBeInTheDocument();
  expect(header).toHaveAttribute("aria-expanded", "true");
  await userEvent.click(header);
  expect(screen.queryByText("ancient question")).toBeNull();
});

test("a day with an unread reply stays open although it is old", async () => {
  window.localStorage.setItem(SEEN_KEY, String(Date.parse(days(6))));
  mockApi({
    "GET /api/conversation": () =>
      json(
        conv([
          message({ id: "m_1", direction: "orch_to_user", text: "unread from days ago", created_at: days(4) }),
          message({ id: "m_2", text: "today question", created_at: ago(20) }),
        ]),
      ),
  });
  renderPage(<Chat />);
  expect(await screen.findByText("unread from days ago")).toBeInTheDocument();
});

test("search covers the loaded messages, and a result opens its day and shows it", async () => {
  mockApi({
    "GET /api/conversation": () =>
      json({
        messages: [
          message({ id: "m_1", text: "please deploy the Changelog task", created_at: days(5) }),
          message({ id: "m_2", direction: "orch_to_user", text: "unrelated", created_at: days(5) }),
          message({ id: "m_3", direction: "orch_to_user", text: "today reply", created_at: ago(20) }),
        ],
        next_before: "m_0",
        orchestrator_on: true,
      }),
  });
  renderPage(<ChatPage />); // CLI Chat Task 3: the search toggle lives in ChatPage's top bar
  await screen.findByText("today reply");
  expect(screen.queryByText(/Changelog task/)).toBeNull(); // in a collapsed day
  await userEvent.click(screen.getByRole("button", { name: "Search chat" }));
  expect(screen.getByText(/Searches the 3 loaded messages only/)).toBeInTheDocument();
  expect(screen.getByText(/Load older/, { selector: "p" })).toBeInTheDocument();
  await userEvent.type(screen.getByLabelText("Search messages"), "changelog");
  expect(await screen.findByText("1 match.")).toBeInTheDocument();
  const result = within(screen.getByRole("list", { name: "Search results" })).getByRole("button");
  expect(result.querySelector("mark")?.textContent).toBe("Changelog");
  await userEvent.click(result);
  // The day opened, the message is in the thread, and it was scrolled to.
  const row = await screen.findByText("please deploy the Changelog task");
  const li = row.closest("li")!;
  await waitFor(() => expect(scrollIntoView.mock.contexts.at(-1)).toBe(li));
  expect(li).toHaveClass("hit");
  expect(screen.queryByRole("search")).toBeNull(); // the panel closed
});

// CLI Chat Task 4: look B: no visible sender; the time and the marker on a
// group's first row; the sr-only sender on every row.
test("a group shows its time once; the channel is never the raw name", async () => {
  // minutes apart, so the four stay in today's open day at any hour
  const t1 = ago(4);
  const t2 = ago(3.5);
  const t3 = ago(2);
  mockApi({
    "GET /api/conversation": () =>
      json(
        conv([
          message({ id: "m_1", channel: "api", text: "first", created_at: t1 }),
          message({ id: "m_2", channel: "api", text: "second", created_at: t2 }),
          message({ id: "m_3", direction: "orch_to_user", channel: "web", text: "reply", created_at: t3 }),
          message({ id: "m_4", channel: "telegram", text: "from my phone", created_at: ago(1) }),
        ]),
      ),
  });
  renderPage(<Chat />);
  await screen.findByText("from my phone");
  const list = screen.getByRole("list", { name: "Conversation" });
  // No visible sender: the marker says who, and screen readers hear it on every row.
  expect(within(list).queryByText("Orchestrator")).toBeNull();
  expect(within(list).queryByText("You")).toBeNull();
  const rows = [...list.querySelectorAll("li.msg")];
  expect(rows).toHaveLength(4);
  expect(rows.map((li) => li.querySelector(".sr-only")?.textContent)).toEqual([
    "You: ",
    "You: ",
    "Orchestrator: ",
    "You: ",
  ]);
  // One time per group, on its first row: [first, second], [reply], [phone] = 3 times, not 4.
  const times = list.querySelectorAll("time");
  expect(times).toHaveLength(3);
  expect(times[0]).toHaveAttribute("datetime", t1);
  expect(times[0]!.textContent).toBe(clock(t1));
  expect(times[0]).toHaveClass("msg-gutter");
  expect(times[0]!.closest(".msg-text")).toBeNull();
  expect(times[0]).toHaveAttribute("title");
  expect(rows.map((li) => li.querySelector(".msg-mark")?.textContent)).toEqual(["›", "", "●", "›"]);
  // Telegram is a quiet line on its group's first row; `api` and `web` never show.
  const via = list.querySelectorAll("p.msg-dim");
  expect(via).toHaveLength(1);
  expect(via[0]).toHaveTextContent("via Telegram");
  expect(via[0]!.closest("li")).toBe(rows[3]);
  expect(list.textContent).not.toMatch(/\bapi\b|\bweb\b/);
});
// end CLI Chat Task 4

test("the strip counts the questions that need you and takes you to the newest", async () => {
  mockApi({
    "GET /api/conversation": () => json(conv([message({ id: "m_1", text: "hi", created_at: ago(30) })])),
    "GET /api/approvals": () =>
      json({
        cards: [
          {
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
            lines: ["$ ls"],
            status: "pending",
            outcome: "pending",
            outcome_line: "",
            created_at: ago(10),
            answered_at: null,
            offer: null,
            group: "g",
            note: "",
            grant_id: null,
          },
        ],
        groups: [],
        notices: [],
      }),
  });
  renderPage(<Chat />);
  const strip = await screen.findByRole("button", { name: "1 question needs you" });
  await userEvent.click(strip);
  const card = screen.getByRole("article", { name: "Approval request" });
  // P2e Task 6: the docked card sits in the dock; its thread row is a note.
  expect((scrollIntoView.mock.contexts.at(-1) as HTMLElement).dataset.key).toBe("c:q_1");
  expect(card.closest(".decision-dock")).not.toBeNull();
  // The approval card keeps its 48 px buttons class context and its keys.
  expect(within(card).getByRole("button", { name: "Allow" })).toBeInTheDocument();
  // Pair Task 26: one row; the full card (Deny too) opens on a click
  await userEvent.click(within(card).getByRole("button", { name: /Queue 409/ }));
  expect(within(card).getByRole("button", { name: "Deny" })).toBeInTheDocument();
});

test("no strip when nothing waits", async () => {
  mockApi({ "GET /api/conversation": () => json(conv([message({ id: "m_1", text: "hi", created_at: ago(30) })])) });
  renderPage(<Chat />);
  await screen.findByText("hi");
  // CLI Chat Task 3: no pill; the footer's "need you" stays, disabled at 0
  expect(document.querySelector(".need-pill")).toBeNull();
  expect(screen.getByRole("button", { name: /need/ })).toBeDisabled();
});

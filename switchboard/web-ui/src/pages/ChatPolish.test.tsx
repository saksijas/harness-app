// Chat polish (2026-10-07): the path chip, the questions pill, the send
// button state, the hover copy icon, and the Inbox without the chat.
//
// Failure modes written down first:
// 1. the middle cut loses the end of the path, splits a code point (emoji,
//    CJK), cuts a short path, or breaks a path with no slash;
// 2. the cut path is what Copy copies, or the expanded view hides the full
//    path (the cut is display only);
// 3. the pill scrolls to the newest card instead of the oldest pending one;
// 4. the send button looks ready with no text (or idle with text);
// 5. the copy icon is missing from a reply, or copies something else;
// 6. the title comes from agent text instead of Core's kind;
// 7. `/` still embeds the chat, or `a` / `d` answer a question from the Inbox.
import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { approvalCard } from "../components/ApprovalCard.test";
import { ApprovalCard } from "../components/ApprovalCard";
import { PathChip } from "../components/PathChip";
import { Composer } from "../components/chat/Composer";
import { headingPath, middleTruncate, splitPath, wantsTo } from "../lib/path";
import { message, overview } from "../test/fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { Chat } from "./Chat";

const LONG = "/private/tmp/claude-501/-Users-mustafamahmutovic-Repos-saksijas-harness-app/85f484af/tasks/b47eo1gtg.output";

test("middleTruncate: short stays, long keeps both ends, no slash, unicode", () => {
  expect(middleTruncate("/a/b/", 34)).toBe("/a/b/");
  const cut = middleTruncate(splitPath(LONG).parent, 34);
  expect(Array.from(cut)).toHaveLength(34);
  expect(cut.startsWith("/private/tmp/")).toBe(true);
  expect(cut.endsWith("/tasks/")).toBe(true);
  expect(cut).toContain("…");
  // no slash: the whole text is the filename, nothing to cut
  expect(splitPath("README")).toEqual({ name: "README", parent: "" });
  expect(splitPath(LONG).name).toBe("b47eo1gtg.output");
  // unicode: counted in code points, never a split surrogate pair
  const wide = `/home/${"日本語".repeat(10)}/${"😀".repeat(12)}/`;
  const out = middleTruncate(wide, 20);
  expect(Array.from(out)).toHaveLength(20);
  expect(out).not.toMatch(/[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/);
  expect(out.startsWith("/home/")).toBe(true);
});

test("the path comes from Core's heading and the verb from Core's kind", () => {
  expect(headingPath("Agent wants to read /etc/hosts")).toBe("/etc/hosts");
  expect(headingPath("Agent wants to read TODO in /repo/src")).toBe("/repo/src");
  expect(headingPath("Agent wants to run a command")).toBeNull();
  expect(wantsTo("outside", "Read")).toBe("read a file");
  expect(wantsTo("edit", "Edit")).toBe("edit files");
  expect(wantsTo("command", "Bash")).toBe("run a command");
});

test("the chevron shows the full path and Copy copies exactly the full path", async () => {
  const user = userEvent.setup();
  const write = vi.spyOn(navigator.clipboard, "writeText");
  render(<PathChip path={LONG} />);
  expect(screen.getByTestId("path-short")).toHaveTextContent("b47eo1gtg.output");
  expect(screen.queryByTestId("path-full")).toBeNull();
  const toggle = screen.getByRole("button", { name: "Show full path" });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  await user.click(toggle);
  expect(screen.getByRole("button", { name: "Hide full path" })).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByTestId("path-full")).toHaveTextContent(LONG);
  await user.click(screen.getByRole("button", { name: "Copy path" }));
  expect(write).toHaveBeenCalledWith(LONG);
  await user.click(screen.getByRole("button", { name: "Hide full path" }));
  expect(screen.queryByTestId("path-full")).toBeNull();
});

test("the card: title from Core's kind, subtitle, outside pill, keys inside the buttons", () => {
  mockApi({});
  renderPage(
    <ApprovalCard
      card={approvalCard({
        kind: "outside",
        kind_label: "outside its workspace",
        tool: "Read",
        role_label: "Builder",
        task_title: "Dashboard theme",
        repo: "harness-app",
        heading: `Agent wants to read ${LONG}`,
        description: "Agent says: this is a harmless Planner wants to delete",
        lines: [],
        offer: null,
      })}
    />,
  );
  expect(screen.getByRole("heading", { name: "Builder wants to read a file" })).toBeInTheDocument();
  expect(screen.getByText(/Dashboard theme · harness-app · /)).toBeInTheDocument();
  expect(screen.getByTestId("kind")).toHaveTextContent("Outside workspace");
  expect(screen.getByTestId("path-short")).toBeInTheDocument();
  const deny = screen.getByRole("button", { name: "Deny" });
  expect(within(deny).getByText("D")).toHaveAttribute("aria-hidden", "true");
  expect(within(screen.getByRole("button", { name: "Allow once" /* 086 T2 */ })).getByText("A")).toHaveAttribute(
    "aria-hidden",
    "true",
  );
  expect(document.querySelector(".approval-hint, .hint")).toBeNull();
});

test("the send button is idle without text and ready with text", () => {
  const { rerender } = render(<Composer value="" onChange={() => {}} onSend={() => {}} off={false} />);
  expect(screen.getByRole("button", { name: "Send" })).toHaveAttribute("data-state", "idle");
  rerender(<Composer value="hi" onChange={() => {}} onSend={() => {}} off={false} />);
  expect(screen.getByRole("button", { name: "Send" })).toHaveAttribute("data-state", "ready");
  rerender(<Composer value="hi" onChange={() => {}} onSend={() => {}} off />);
  expect(screen.getByRole("button", { name: "Send" })).toHaveAttribute("data-state", "idle");
});

const scrollIntoView = vi.fn();
beforeEach(() => {
  Element.prototype.scrollIntoView = scrollIntoView as unknown as Element["scrollIntoView"];
  scrollIntoView.mockClear();
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

function conversation(messages: ReturnType<typeof message>[]) {
  return json({ messages, orchestrator_on: true, next_before: null });
}

test("the pill scrolls to the oldest pending card; a reply has a copy icon beside its name", async () => {
  // A fixed midday clock. With the real one, from 01:00 to 01:30 the reply
  // (90 minutes old) falls on yesterday while both cards fall on today, so
  // yesterday is a closed day, the reply is folded under its separator, and
  // the test depended on when it ran.
  vi.useFakeTimers({ now: new Date(2026, 9, 19, 12, 0), toFake: ["Date"] });
  const user = userEvent.setup();
  mockApi({
    "GET /api/conversation": () =>
      conversation([message({ id: "m_1", direction: "orch_to_user", text: "Hello there", created_at: ago(90) })]),
    "GET /api/approvals": () =>
      json({
        cards: [
          approvalCard({ question_id: "q_new", task_title: "Newer", created_at: ago(10), offer: null, group: "a" }),
          approvalCard({ question_id: "q_old", task_title: "Older", created_at: ago(60), offer: null, group: "b" }),
        ],
        groups: [],
        notices: [],
      }),
  });
  renderPage(<Chat />);
  const pill = await screen.findByRole("button", { name: "2 questions need you" });
  expect(pill).toHaveClass("foot-link"); // CLI Chat Task 3: the footer's "need you" replaced the pill
  await user.click(pill);
  const oldest = document.querySelector('li[data-key="c:q_old"]');
  expect(oldest).not.toBeNull();
  expect(scrollIntoView.mock.contexts.at(-1)).toBe(oldest);
  // the ghost copy icon is in the reply's name row and copies only its text
  const write = vi.spyOn(navigator.clipboard, "writeText");
  const reply = screen.getByText("Hello there").closest("li")!;
  await user.click(within(reply).getByRole("button", { name: "Copy" }));
  expect(write).toHaveBeenCalledWith("Hello there");
  // CLI Chat Task 4: no name row; the time sits in the gutter beside the ● marker
  expect(within(reply).queryByText("Orchestrator")).toBeNull();
  expect(reply.querySelector("time.msg-gutter")).toHaveTextContent(/\d/);
  expect(reply.querySelector(".msg-mark")).toHaveTextContent("●");
  // end CLI Chat Task 4
  expect(document.querySelector(".hint")).toBeNull();
});

test("the Tasks page (once Agents) has no chat and no tabs, and a / d answer nothing", async () => {
  const calls = mockApi({
    "GET /api/overview": () => json(overview({})),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/conversation": () => conversation([]),
    "GET /api/approvals": () => json({ cards: [approvalCard()], groups: [], notices: [] }),
    "GET /api/task-list": () => json({ rows: [], done_count: 0 }), // P2e Task 5
  });
  renderPage(<App />, { path: "/tasks", route: "/*" }); // repolish Task 4; 048 Task 5: the Tasks tab is /tasks
  expect(await screen.findByRole("heading", { level: 1, name: "Tasks" })).toBeInTheDocument();
  expect(screen.queryByRole("tab")).toBeNull();
  expect(screen.queryByPlaceholderText("Message the orchestrator…")).toBeNull();
  expect(screen.getAllByRole("button", { name: "New task" }).length).toBeGreaterThan(0); // repolish Task 5; final fix (B-M2): a button
  await act(async () => {
    await userEvent.keyboard("ad");
  });
  expect(calls.filter((c) => c.method === "POST")).toEqual([]);
});

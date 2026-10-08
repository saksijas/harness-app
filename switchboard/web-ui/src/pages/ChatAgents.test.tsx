// The agents panel on the Chat page (chat-agents).
//
// Failure modes written down first:
// 1. the panel shows on `/` or is missing on `/chat`;
// 2. a waiting run is not first, or queued tasks are missing;
// 3. agent text becomes elements;
// 4. a live event does not change the activity line;
// 5. "Question waiting" navigates away instead of scrolling to a card in the thread;
// 6. the drawer does not open, close on Esc/scrim/Close, or leaks under 1100px;
// 7. j/k move rows while typing in the composer or outside the panel, or a/d break.
import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { approvalCard } from "../components/ApprovalCard.test";
import { activeRun, event, message, overview, task } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";

const scrollIntoView = vi.fn();
beforeEach(() => {
  Element.prototype.scrollIntoView = scrollIntoView as unknown as Element["scrollIntoView"];
  scrollIntoView.mockClear();
});
afterEach(() => vi.unstubAllGlobals());

const runs = [
  activeRun({ id: "r_1", title: "Calm one", status: "running" }),
  activeRun({ id: "r_2", title: "Stuck one", status: "waiting", pending_question_id: "q_new" }),
  activeRun({ id: "r_3", title: "Broken one", status: "failed" }),
];

function routes(over: Record<string, () => Response> = {}) {
  return mockApi({
    "GET /api/overview": () =>
      json(overview({ runs, queue: [task({ id: "t_q", title: "Later task" })] })),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/conversation": () =>
      json({ messages: [message({ direction: "orch_to_user", text: "Hi" })], orchestrator_on: true, next_before: null }),
    "GET /api/approvals": () =>
      json({ cards: [approvalCard({ question_id: "q_new", offer: null, group: "a" })], groups: [], notices: [] }),
    ...over,
  });
}

function narrow(matches: boolean) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
}

test("the panel is on /chat (redirected to /), not on /agents", async () => {
  routes();
  const chat = renderPage(<App />, { path: "/chat", route: "/*" });
  const panel = await screen.findByRole("complementary");
  expect(await within(panel).findByText("Stuck one")).toBeInTheDocument();
  chat.unmount();
  routes();
  renderPage(<App />, { path: "/agents", route: "/*" }); // repolish Task 4
  expect(await screen.findByRole("heading", { name: "Agents" })).toBeInTheDocument();
  expect(screen.queryByRole("complementary")).toBeNull();
  expect(screen.queryByPlaceholderText("Message the orchestrator…")).toBeNull();
});

test("waiting first, then the rest, then Queued", async () => {
  routes();
  renderPage(<App />, { path: "/chat", route: "/*" });
  const panel = await screen.findByRole("complementary");
  await within(panel).findByText("Stuck one");
  const rows = within(panel).getAllByRole("listitem").filter((li) => li.closest("ul.agents"));
  expect(rows.map((r) => r.querySelector("a")?.textContent)).toEqual(["Stuck one", "Calm one", "Broken one"]);
  expect(rows[0]).toHaveClass("needs-you");
  expect(within(panel).getByRole("heading", { name: "Queued" })).toBeInTheDocument();
  expect(within(panel).getByRole("link", { name: "Later task" })).toHaveAttribute("href", "/tasks/t_q");
});

test("hostile agent text stays inert and a live event changes the line", async () => {
  let latest = event({ kind: "run.message", data: { text: "<script>1</script> hi" } });
  routes({
    "GET /api/overview": () =>
      json(
        overview({
          runs: [
            activeRun({ id: "r_h", title: "<img src=x onerror=alert(1)>", role: "<b>x</b>", latest }),
          ],
        }),
      ),
  });
  renderPage(<App />, { path: "/chat", route: "/*" });
  const panel = await screen.findByRole("complementary");
  await within(panel).findByText(/hi$/);
  expect(panel.querySelector("img, b, script")).toBeNull();
  latest = event({ id: 99, subject_id: "r_h", kind: "run.tool", data: { tool: "Bash", summary: "rm -rf /" } });
  await act(async () => {
    latestSource().emit(latest);
  });
  expect(await within(panel).findByText("Running a command")).toBeInTheDocument();
  expect(panel).not.toHaveTextContent("rm -rf");
});

test("Question waiting scrolls to the card in the thread", async () => {
  const user = userEvent.setup();
  routes();
  renderPage(<App />, { path: "/chat", route: "/*" });
  const panel = await screen.findByRole("complementary");
  const link = await within(panel).findByRole("link", { name: "Question waiting" });
  await vi.waitFor(() => expect(document.querySelector('li[data-key="c:q_new"]')).not.toBeNull());
  await user.click(link);
  expect(scrollIntoView.mock.contexts.at(-1)).toBe(document.querySelector('li[data-key="c:q_new"]'));
  expect(screen.queryByText("elsewhere")).toBeNull();
});

test("Question waiting links on when the card is not in the thread", async () => {
  const user = userEvent.setup();
  routes({ "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }) });
  renderPage(<App />, { path: "/chat", route: "/*" });
  const link = await screen.findByRole("link", { name: "Question waiting" });
  expect(link).toHaveAttribute("href", "/questions/q_new");
  await user.click(link);
  expect(scrollIntoView).not.toHaveBeenCalled();
});

test("under 1100px: the Agents button opens a drawer; Esc, Close and the scrim close it", async () => {
  narrow(false);
  const user = userEvent.setup();
  routes();
  renderPage(<App />, { path: "/chat", route: "/*" });
  expect(screen.queryByRole("complementary")).toBeNull();
  const open = await screen.findByRole("button", { name: /^Agents\s*3$/ });
  await user.click(open);
  const dialog = screen.getByRole("dialog", { name: "Agents" });
  expect(dialog).toHaveAttribute("aria-modal", "true");
  expect(await within(dialog).findByText("Stuck one")).toBeInTheDocument();
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  await user.click(open);
  await user.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  await user.click(open);
  await user.click(screen.getByTestId("agents-scrim"));
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("the drawer traps Tab", async () => {
  narrow(false);
  const user = userEvent.setup();
  routes();
  renderPage(<App />, { path: "/chat", route: "/*" });
  await user.click(await screen.findByRole("button", { name: /^Agents/ }));
  const dialog = screen.getByRole("dialog");
  await within(dialog).findByText("Stuck one");
  const stops = dialog.querySelectorAll<HTMLElement>("a[href], button");
  stops[stops.length - 1]!.focus();
  await user.tab();
  expect(dialog.contains(document.activeElement)).toBe(true);
  expect(document.activeElement).toBe(stops[0]);
  await user.tab({ shift: true });
  expect(document.activeElement).toBe(stops[stops.length - 1]);
});

test("j/k move between rows only inside the panel; the composer never triggers them", async () => {
  const user = userEvent.setup();
  routes();
  renderPage(<App />, { path: "/chat", route: "/*" });
  const panel = await screen.findByRole("complementary");
  const first = await within(panel).findByRole("link", { name: "Stuck one" });
  // focus outside the panel: j does nothing
  await user.keyboard("j");
  expect(panel.querySelector("li.selected")).toBeNull();
  // typing in the composer
  const box = await screen.findByPlaceholderText("Message the orchestrator…");
  await user.type(box, "jkjk");
  expect(box).toHaveValue("jkjk");
  expect(panel.querySelector("li.selected")).toBeNull();
  // inside the panel
  first.focus();
  await user.keyboard("j");
  expect(document.activeElement).toBe(within(panel).getByRole("link", { name: "Calm one" }));
  expect(panel.querySelector("li.selected")).toHaveTextContent("Calm one");
  await user.keyboard("k");
  expect(document.activeElement).toBe(first);
});

test("a answers the pending card when the composer is empty and not focused", async () => {
  const user = userEvent.setup();
  const calls = routes({
    "POST /api/questions/q_new/answer": () => json({}),
  } as never);
  renderPage(<App />, { path: "/chat", route: "/*" });
  await screen.findByRole("link", { name: "Question waiting" });
  await vi.waitFor(() => expect(document.querySelector('li[data-key="c:q_new"]')).not.toBeNull());
  await user.keyboard("a");
  await vi.waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
  const box = screen.getByPlaceholderText("Message the orchestrator…");
  const before = calls.filter((c) => c.method === "POST").length;
  await user.type(box, "a");
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(before);
});

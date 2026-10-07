import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { activeRun, event, message, overview, task } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Dashboard } from "./Dashboard";

// Failure modes: panes without landmarks/names; Chat tab not reachable by
// keyboard; phone page opens on Chat; the count of agents waiting on you
// missing; the live line not updating; typing in the chat triggering the
// agents' j/k/Enter hotkeys.

const data = overview({
  runs: [
    activeRun({
      id: "r_1",
      title: "Fix the README",
      latest: event({ kind: "run.tool", data: { tool: "Grep", summary: "secret_[a-z]+" } }),
    }),
    activeRun({ id: "r_2", title: "Add a changelog", status: "waiting", pending_question_id: "q_9" }),
  ],
  queue: [task({ id: "t_a", title: "First" })],
  pending_questions: 1,
});

function api(runs = data.runs) {
  return mockApi({
    "GET /api/overview": () => json({ ...data, runs }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/conversation": () =>
      json({ messages: [message({ text: "hello orchestrator" })], orchestrator_on: true, next_before: null }),
    "GET /api/approvals": () => json({ approvals: [] }),
  });
}

test("agents on the left, chat on the right, in named panels", async () => {
  api();
  renderPage(<Dashboard />);
  const agents = await screen.findByRole("tabpanel", { name: "Agents" });
  const chat = screen.getByRole("tabpanel", { name: "Chat" });
  expect(agents.compareDocumentPosition(chat) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(await within(agents).findByRole("heading", { name: "Agents" })).toBeInTheDocument();
  expect(await within(agents).findByRole("region", { name: "Needs you" })).toBeInTheDocument();
  expect(await within(chat).findByRole("heading", { name: "Orchestrator" })).toBeInTheDocument();
  expect(within(agents).getByLabelText("Latest activity of Fix the README")).toHaveTextContent(
    "Searching the code",
  );
  expect(agents).not.toHaveTextContent("secret_");
});

test("on a phone the tabs open on Agents and show the waiting count", async () => {
  api();
  const view = renderPage(<Dashboard />);
  const tablist = await screen.findByRole("tablist", { name: "Dashboard" });
  const agentsTab = within(tablist).getByRole("tab", { name: /^Agents/ });
  const chatTab = within(tablist).getByRole("tab", { name: "Chat" });
  expect(agentsTab).toHaveAttribute("aria-selected", "true");
  expect(chatTab).toHaveAttribute("aria-selected", "false");
  await waitFor(() => expect(agentsTab).toHaveAccessibleName("Agents, 1 waiting on you"));
  expect(agentsTab).toHaveTextContent("1");
  expect(view.container.querySelector(".dashboard")).toHaveAttribute("data-pane", "agents");
});

test("the Chat tab selects the chat; the Agents tab comes back", async () => {
  api();
  renderPage(<Dashboard />);
  await userEvent.click(await screen.findByRole("tab", { name: "Chat" }));
  expect(screen.getByRole("tab", { name: "Chat" })).toHaveAttribute("aria-selected", "true");
  expect(document.querySelector(".dashboard")).toHaveAttribute("data-pane", "chat");
  await userEvent.click(screen.getByRole("tab", { name: /^Agents/ }));
  expect(document.querySelector(".dashboard")).toHaveAttribute("data-pane", "agents");
});

test("?pane=chat on load selects the chat", async () => {
  api();
  renderPage(<Dashboard />, { path: "/?pane=chat", route: "/" });
  expect(await screen.findByRole("tab", { name: "Chat" })).toHaveAttribute("aria-selected", "true");
});

test("tabs move with the arrow keys (roving focus)", async () => {
  api();
  renderPage(<Dashboard />);
  const agentsTab = await screen.findByRole("tab", { name: /^Agents/ });
  expect(agentsTab).toHaveAttribute("tabindex", "0");
  expect(screen.getByRole("tab", { name: "Chat" })).toHaveAttribute("tabindex", "-1");
  agentsTab.focus();
  await userEvent.keyboard("{ArrowRight}");
  expect(screen.getByRole("tab", { name: "Chat" })).toHaveFocus();
  expect(screen.getByRole("tab", { name: "Chat" })).toHaveAttribute("aria-selected", "true");
});

test("a live run event refreshes the activity line", async () => {
  let runs = data.runs;
  api();
  mockApi({
    "GET /api/overview": () => json({ ...data, runs }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/conversation": () => json({ messages: [], orchestrator_on: true, next_before: null }),
    "GET /api/approvals": () => json({ approvals: [] }),
  });
  renderPage(<Dashboard />);
  const line = await screen.findByLabelText("Latest activity of Fix the README");
  expect(line).toHaveTextContent("Searching the code");
  const latest = event({ id: 12, kind: "run.tool", data: { tool: "Read", summary: "/abs/quota.py" } });
  runs = [activeRun({ ...data.runs[0], latest }), activeRun(data.runs[1])];
  act(() => latestSource().emit(latest));
  await waitFor(() =>
    expect(screen.getByLabelText("Latest activity of Fix the README")).toHaveTextContent("Reading a file"),
  );
});

test("typing in the chat box does not fire the agents' j/k/Enter", async () => {
  api();
  renderPage(<Dashboard />);
  const box = await screen.findByLabelText("Message to the orchestrator");
  await userEvent.click(box);
  await userEvent.keyboard("jk{Enter}");
  expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
});

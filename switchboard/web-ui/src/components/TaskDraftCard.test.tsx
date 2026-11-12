// repolish Task 24: task-draft cards in the chat (spec §15.3, R11).
//
// Failure modes written first:
// 1. a draft the operator made on the dashboard shows a card in the chat;
// 2. Start double-queues (the second call's 409 must show inline);
// 3. Later deletes or queues the task instead of only collapsing the card;
// 4. Edit loses the draft's repo or mode (or its id, so the old draft stays);
// 5. an old task without origin breaks the chat.
import { fireEvent, screen, waitFor, within } from "@testing-library/react"; // final fix: fireEvent
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { persona, task } from "../test/fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../test/utils";

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn() as unknown as Element["scrollIntoView"];
  Element.prototype.setPointerCapture = vi.fn();
  Element.prototype.releasePointerCapture = vi.fn();
  Element.prototype.hasPointerCapture = vi.fn(() => false);
  try {
    window.localStorage.removeItem("sb.draftLater");
  } catch {
    // no storage
  }
});
afterEach(() => vi.unstubAllGlobals());

const draft = (over: Parameters<typeof task>[0] = {}) =>
  task({
    id: "t_d",
    status: "draft",
    title: "Bump the lockfile",
    short_title: "Bump lockfile",
    origin: "orchestrator",
    ...over,
  });

function chat(drafts: ReturnType<typeof task>[], over: Parameters<typeof mockApi>[0] = {}) {
  const calls = mockApi({
    "GET /api/overview": () =>
      json({ runs: [], tasks: [], queue: [], drafts, pending_questions: 0 }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/conversation": () => json({ messages: [], orchestrator_on: true, next_before: null }),
    "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }),
    "GET /api/repos": () =>
      json([
        { alias: "app", default_branch: "main" },
        { alias: "web", default_branch: "main" },
      ]),
    "GET /api/personas": () => json([]),
    ...over,
  });
  renderPage(<App />, { path: "/chat", route: "/*" }); // P2e Task 5: Chat moved to /chat
  return calls;
}

describe("TaskDraftCard", () => {
  it("shows a card for an orchestrator draft with the repo and role", async () => {
    chat([draft({ repo: "web", mode: "plan" })]);
    const card = await screen.findByRole("article", { name: "Task draft" });
    expect(within(card).getByRole("heading", { name: "Draft: Bump lockfile" })).toBeInTheDocument();
    expect(card).toHaveTextContent("web · Plan");
    for (const label of ["Start", "Edit", "Later"]) {
      expect(within(card).getByRole("button", { name: label })).toBeInTheDocument();
    }
  });

  it("shows none for a dashboard draft or an old task without origin", async () => {
    chat([
      draft({ id: "t_a", origin: "dashboard" }),
      draft({ id: "t_b", origin: null }),
      draft({ id: "t_c", origin: undefined }),
    ]);
    await screen.findByRole("textbox", { name: "Message to the orchestrator" });
    expect(screen.queryByRole("article", { name: "Task draft" })).toBeNull();
  });

  it("Start queues once; a second click's 409 shows inline", async () => {
    const user = userEvent.setup();
    const calls = chat([draft()], {
      "POST /api/tasks/t_d/queue": () => json({ detail: "task is queued, not a draft" }, 409),
    });
    const card = await screen.findByRole("article", { name: "Task draft" });
    await user.click(within(card).getByRole("button", { name: "Start" }));
    expect(await within(card).findByRole("alert")).toHaveTextContent("task is queued, not a draft");
    expect(calls.filter((c) => c.path === "/api/tasks/t_d/queue")).toHaveLength(1);
  });

  it("Later collapses the card and keeps the task", async () => {
    const user = userEvent.setup();
    const calls = chat([draft()]);
    const card = await screen.findByRole("article", { name: "Task draft" });
    await user.click(within(card).getByRole("button", { name: "Later" }));
    expect(await screen.findByText(/Left as a draft/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start" })).toBeNull();
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
  });

  it("Edit opens the sheet with title, body, repo and mode; saving closes the old draft", async () => {
    const user = userEvent.setup();
    const calls = chat([draft({ repo: "web", mode: "plan", body: "Do the thing" })], {
      "GET /api/personas": () => json([persona()]),
      "POST /api/tasks": () => json({ id: "t_new", refused: null }, 201),
      "GET /api/tasks/t_d": () => json(draft({ repo: "web", mode: "plan" })),
      "POST /api/tasks/t_d/close": () => json(task({ id: "t_d", status: "cancelled" })),
    });
    const card = await screen.findByRole("article", { name: "Task draft" });
    await user.click(within(card).getByRole("button", { name: "Edit" }));
    const dialog = await screen.findByRole("dialog", { name: "New task" });
    expect(await within(dialog).findByRole("textbox", { name: "Title" })).toHaveValue("Bump the lockfile"); // 083 F1: the form loads as a chunk
    expect(within(dialog).getByRole("textbox", { name: /what should the agent do/i })).toHaveValue(
      "Do the thing",
    );
    await waitFor(() => expect(within(dialog).getByRole("combobox", { name: "Repository" })).toHaveValue("web")); // the repos load after the form chunk
    expect(within(dialog).getByRole("radio", { name: "Investigate" })).toBeChecked(); // P2e Task 5
    expect(within(dialog).queryByRole("group", { name: "Templates" })).toBeNull();
    const save = within(dialog).getByRole("button", { name: "Save as draft" });
    await waitFor(() => expect(save).toBeEnabled()); // the personas have loaded
    await user.click(save);
    await waitFor(() => expect(calls.map((c) => `${c.method} ${c.path}`)).toContain("POST /api/tasks/t_d/close"));
    const made = calls.find((c) => c.method === "POST" && c.path === "/api/tasks")
      ?.body as Record<string, unknown>;
    expect(made).toMatchObject({ title: "Bump the lockfile", repo: "web", mode: "plan" });
    expect(calls.find((c) => c.path === "/api/tasks/t_d/close")?.body).toEqual({
      status: "cancelled",
    });
  });

  async function editAndSave(calls: ReturnType<typeof chat>, user: ReturnType<typeof userEvent.setup>) {
    const card = await screen.findByRole("article", { name: "Task draft" });
    await user.click(within(card).getByRole("button", { name: "Edit" }));
    const dialog = await screen.findByRole("dialog", { name: "New task" });
    const save = within(dialog).getByRole("button", { name: "Save as draft" });
    await waitFor(() => expect(save).toBeEnabled());
    await user.click(save);
    return { calls, dialog };
  }

  it("Edit keeps the original when it was started meanwhile, and says so", async () => {
    const user = userEvent.setup();
    const calls = chat([draft()], {
      "POST /api/tasks": () => json({ id: "t_new", refused: null }, 201),
      "GET /api/tasks/t_d": () => json(draft({ status: "active" })),
      "POST /api/tasks/t_d/close": () => json(task({ id: "t_d", status: "cancelled" })),
    });
    const { dialog } = await editAndSave(calls, user);
    expect(await within(dialog).findByRole("status")).toHaveTextContent(/already started/);
    expect(calls.some((c) => c.path === "/api/tasks/t_d/close")).toBe(false);
  });

  it("a failed close is shown, not swallowed", async () => {
    const user = userEvent.setup();
    const calls = chat([draft()], {
      "POST /api/tasks": () => json({ id: "t_new", refused: null }, 201),
      "GET /api/tasks/t_d": () => json(draft()),
      "POST /api/tasks/t_d/close": () => json({ detail: "boom" }, 500),
    });
    const { dialog } = await editAndSave(calls, user);
    expect(await within(dialog).findByRole("status")).toHaveTextContent(/could not be cancelled/);
  });

  it("dismissing the edit drops the draft id: a later save cancels nothing", async () => {
    const user = userEvent.setup();
    const calls = chat([draft()], {
      "POST /api/tasks": () => json({ id: "t_new", refused: null }, 201),
      "GET /api/tasks/t_d": () => json(draft()),
      "POST /api/tasks/t_d/close": () => json(task({ id: "t_d", status: "cancelled" })),
    });
    const card = await screen.findByRole("article", { name: "Task draft" });
    await user.click(within(card).getByRole("button", { name: "Edit" }));
    await screen.findByRole("dialog", { name: "New task" });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await user.click(screen.getAllByRole("button", { name: "New task" })[0]!); // 086 T4: the composer's +, then the phone's New tab
    const dialog = await screen.findByRole("dialog", { name: "New task" });
    const save = within(dialog).getByRole("button", { name: "Save as draft" });
    await waitFor(() => expect(save).toBeEnabled());
    await user.click(save);
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/tasks")).toBe(true));
    expect(calls.some((c) => c.path.startsWith("/api/tasks/t_d"))).toBe(false);
  });

  // repolish final fix (B-M1): leaving the page closes the sheet like a
  // dismiss does, so the edit's draft id goes too
  it("leaving the page during an edit drops the draft id: a later save cancels nothing", async () => {
    mockMatchMedia(true); // Pair Task 25: Tasks is behind the phone's More
    const user = userEvent.setup();
    const calls = chat([draft()], {
      "POST /api/tasks": () => json({ id: "t_new", refused: null }, 201),
      "GET /api/tasks/t_d": () => json(draft()),
      "POST /api/tasks/t_d/close": () => json(task({ id: "t_d", status: "cancelled" })),
    });
    const card = await screen.findByRole("article", { name: "Task draft" });
    await user.click(within(card).getByRole("button", { name: "Edit" }));
    await screen.findByRole("dialog", { name: "New task" });
    // a route change with the sheet open (as a form in the sheet or Back does)
    fireEvent.click(screen.getAllByRole("link", { name: /^Runs/, hidden: true })[0]!);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getAllByRole("link", { name: /^Chat/ })[0]!);
    await user.click(await screen.findByRole("button", { name: "New task" }));
    const dialog = await screen.findByRole("dialog", { name: "New task" });
    const save = within(dialog).getByRole("button", { name: "Save as draft" });
    await waitFor(() => expect(save).toBeEnabled());
    await user.click(save);
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/tasks")).toBe(true));
    expect(calls.some((c) => c.path.startsWith("/api/tasks/t_d"))).toBe(false);
  });
  // end repolish final fix

  it("after a refused start the edit is spent: saving again closes nothing twice", async () => {
    const user = userEvent.setup();
    const calls = chat([draft()], {
      "POST /api/tasks": () =>
        json({ id: "t_new", refused: { error: "no slot", code: "x" } }, 201),
      "GET /api/tasks/t_d": () => json(draft()),
      "POST /api/tasks/t_d/close": () => json(task({ id: "t_d", status: "cancelled" })),
    });
    const { dialog } = await editAndSave(calls, user);
    expect(await within(dialog).findByText(/Created, but not started/)).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Save as draft" }));
    await waitFor(() => expect(calls.filter((c) => c.path === "/api/tasks")).toHaveLength(2));
    expect(calls.filter((c) => c.path === "/api/tasks/t_d/close")).toHaveLength(1);
  });

  it("Later shows when it was pressed", async () => {
    const user = userEvent.setup();
    chat([draft({ created_at: "2020-01-01T08:00:00+00:00" })]);
    const card = await screen.findByRole("article", { name: "Task draft" });
    await user.click(within(card).getByRole("button", { name: "Later" }));
    const raw = JSON.parse(window.localStorage.getItem("sb.draftLater") ?? "{}") as Record<string, string>;
    expect(Date.now() - Date.parse(raw.t_d ?? "")).toBeLessThan(60_000);
  });
});

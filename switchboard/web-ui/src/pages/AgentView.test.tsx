// 048 Task 6 (spec 2026-11-03-048-050 §3.6; plan P6): one agent's view.
//
// Ways it can fail, written first:
// 1. Ask is not the default, or it sends to the run (it must post to
//    /agents/{id}/ask and say the agent is not interrupted);
// 2. Steer shows for an agent that cannot be steered, or sends without a
//    confirm, or not to /runs/{id}/send;
// 3. the asks are not listed newest last, or do not open their transcript;
// 4. the header misses the task link, the Sessions link of a run, or (the
//    orchestrator chat) the link to Chat.
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, beforeEach, describe, expect, it } from "vitest";
import { App } from "../App";
import { json, renderApp } from "../test/utils";

class FakeSource {
  onmessage: unknown = null;
  onerror: unknown = null;
  readyState = 1;
  addEventListener() {}
  close() {}
}

beforeAll(() => {
  (globalThis as unknown as { EventSource: unknown }).EventSource = FakeSource;
});
// jsdom lays nothing out: give boxes a size, so the virtual list has rows
const sized = ["clientHeight", "clientWidth"] as const;
beforeEach(() => {
  for (const prop of sized) Object.defineProperty(HTMLElement.prototype, prop, { configurable: true, value: 800 });
});
afterEach(() => {
  for (const prop of sized) delete (HTMLElement.prototype as unknown as Record<string, unknown>)[prop];
});

const detail = (over: Record<string, unknown> = {}) => ({
  id: "r_1",
  source: "run",
  role: "agent · build",
  label: "Fix login",
  repo: "app",
  task_id: "t_1",
  account: "claude-a",
  state: "running",
  started_at: "2026-11-03T10:00:00Z",
  ended_at: null,
  last_line: "",
  run_id: "r_1",
  can_steer: true,
  cost_usd: null,
  parent_id: null,
  worktree: "/w",
  ...over,
});

const ask = (id: string, label: string, started: string) => ({
  ...detail({ id, source: "session", role: "ask", label, run_id: null, can_steer: false, state: "ended", started_at: started }),
});

const page = (body: string) => ({
  entries: [{ seq: 1, at: "2026-11-03T10:00:00Z", kind: "assistant", source: null, tool: null, tool_id: null, is_error: null, body, body_bytes: body.length, preview: false, body_url: null }],
  next_before: null,
  legacy: false,
});

function routes(over: Record<string, unknown> = {}) {
  return {
    "GET /api/agents/r_1": () => json(detail(over)),
    "GET /api/agents/r_1/asks": () => json([ask("ag_a", "Ask: first?", "2026-11-03T10:01:00Z"), ask("ag_b", "Ask: second?", "2026-11-03T10:02:00Z")]),
    "GET /api/agents/r_1/transcript": () => json(page("Running pytest")),
    "GET /api/agents/ag_a/transcript": () => json(page("First answer")),
    "GET /api/agents/ag_b/transcript": () => json(page("Second answer")),
    "POST /api/agents/r_1/ask": () => json({ ask_id: "ag_c" }, 202),
    "POST /api/runs/r_1/send": () => json({ ok: true }),
    "GET /api/tasks/t_1/control": () => json({ task_id: null, can_take_over: false, paused: false, by: null, publishing: false }),
  };
}

describe("Agent view", () => {
  it("shows the header links, the transcript and the asks newest last", async () => {
    renderApp(<App />, { route: "/agents/r_1", routes: routes() });
    expect(await screen.findByRole("heading", { level: 1, name: "Fix login" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the task" })).toHaveAttribute("href", "/tasks/t_1");
    expect(screen.getByRole("link", { name: "Open in Sessions" })).toHaveAttribute("href", "/workspace/s/r_1");
    expect(await screen.findByText("Running pytest")).toBeInTheDocument();
    const asks = await screen.findByRole("region", { name: "Asks" });
    const folds = within(asks).getAllByRole("group");
    expect(folds.map((f) => f.querySelector("summary")?.textContent)).toEqual([
      expect.stringContaining("Ask: first?"),
      expect.stringContaining("Ask: second?"),
    ]);
    expect(folds[1]).toHaveAttribute("open");
    expect(await within(folds[1]!).findByText("Second answer")).toBeInTheDocument();
  });

  it("asks by default, without interrupting the agent", async () => {
    const { calls } = renderApp(<App />, { route: "/agents/r_1", routes: routes() });
    expect(await screen.findByText("The agent is not interrupted.")).toBeInTheDocument();
    const [mode, send] = screen.getAllByRole("button", { name: "Ask" });
    expect(mode).toHaveAttribute("aria-pressed", "true");
    await userEvent.type(screen.getByRole("textbox", { name: "Ask about this agent" }), "What are you doing?");
    await userEvent.click(send!);
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/agents/r_1/ask")).toBe(true));
    const post = calls.find((c) => c.path === "/api/agents/r_1/ask")!;
    expect(post.body).toEqual({ question: "What are you doing?" });
    expect(calls.some((c) => c.path === "/api/runs/r_1/send")).toBe(false);
  });

  it("steers only when it can, with a confirm, through the run's send", async () => {
    const { calls } = renderApp(<App />, { route: "/agents/r_1", routes: routes() });
    await userEvent.click(await screen.findByRole("button", { name: "Steer" }));
    expect(screen.getByText("Changes what the agent does.")).toBeInTheDocument();
    await userEvent.type(screen.getByRole("textbox", { name: "Message the agent" }), "Stop and run the linter");
    await userEvent.click(screen.getByRole("button", { name: "Send" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(calls.some((c) => c.path === "/api/runs/r_1/send")).toBe(false);
    await userEvent.click(within(dialog).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/runs/r_1/send")).toBe(true));
  });

  it("no Steer for an agent that cannot be steered; the chat links to Chat", async () => {
    renderApp(<App />, {
      route: "/agents/r_1",
      routes: routes({ source: "session", role: "orchestrator", label: "Orchestrator chat", run_id: null, can_steer: false, task_id: null }),
    });
    expect(await screen.findByRole("link", { name: "Steer it in Chat" })).toHaveAttribute("href", "/chat");
    expect(screen.queryByRole("button", { name: "Steer" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Open in Sessions" })).toBeNull();
  });
});

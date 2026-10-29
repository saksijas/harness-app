/*
 * workspace Task 6 review fix: switching sessions starts the session view
 * afresh (SessionScreen is keyed by run).
 *
 * Ways it can fail, written before the fix:
 * 1. the find bar, its query or its hit carried over to the other session;
 * 2. the other session's transcript not loaded (the old one still shown);
 * 3. (with the composer) a draft carried over, so Enter sends it to the
 *    other agent.
 */
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import type { TreeSession, TreeWorktree } from "../api/types";
import { json, mockMatchMedia, renderApp } from "../test/utils";

// jsdom lays nothing out: give boxes a size, so the virtual list has rows
const sized = ["clientHeight", "clientWidth"] as const;
beforeEach(() => {
  for (const prop of sized) Object.defineProperty(HTMLElement.prototype, prop, { configurable: true, value: 800 });
});
afterEach(() => {
  for (const prop of sized) delete (HTMLElement.prototype as unknown as Record<string, unknown>)[prop];
  vi.unstubAllGlobals();
});

const session = (run_id: string): TreeSession => ({
  run_id,
  agent_id: null,
  role: "build",
  runtime: "claude",
  state: "idle",
  quiet_minutes: null,
  age_seconds: 60,
  last_line: "",
  permission_mode: "asks",
});
const worktree = (key: string, title: string, run: string): TreeWorktree => ({
  key,
  kind: "task",
  path: `/w/app/${key}`,
  branch: `sb/${key}`,
  task_id: key,
  task_title: title,
  dirty: false,
  ahead: 0,
  behind: 0,
  sessions: [session(run)],
  earlier: [],
});
const TREE = {
  repos: [
    { alias: "app", default_branch: "main", worktrees: [worktree("t_1", "First", "r_1"), worktree("t_2", "Second", "r_2")] },
  ],
};
const page = (text: string) => ({
  entries: [
    {
      seq: 1, at: "2026-10-29T10:00:00+00:00", kind: "assistant", source: null, tool: null,
      tool_id: null, is_error: null, body: text, body_bytes: text.length, preview: false, body_url: null,
    },
  ],
  next_before: null,
  legacy: false,
});
const ROUTES = {
  "GET /api/workspace/tree": () => json(TREE),
  "GET /api/runs/r_1/transcript": () => json(page("alpha one")),
  "GET /api/runs/r_2/transcript": () => json(page("beta two")),
  "GET /api/tasks/t_1/control": () => json({ task_id: null, can_take_over: false, paused: false, by: null, publishing: false }),
  "GET /api/tasks/t_2/control": () => json({ task_id: null, can_take_over: false, paused: false, by: null, publishing: false }),
};

async function toSecond() {
  const row = document.querySelector<HTMLElement>('[data-run="r_2"]');
  expect(row).not.toBeNull();
  await userEvent.click(row!);
  expect(await screen.findByText("beta two")).toBeInTheDocument(); // 2
}

describe("switching sessions", () => {
  it("1, 2. the find bar starts closed and empty on the other session", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/workspace/s/r_1", routes: ROUTES });
    expect(await screen.findByText("alpha one")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Find" }));
    await userEvent.type(screen.getByRole("searchbox", { name: "Find in transcript" }), "alpha");
    expect(screen.getByText("1 found")).toBeInTheDocument();
    await toSecond();
    await waitFor(() => expect(screen.queryByRole("searchbox", { name: "Find in transcript" })).toBeNull());
    expect(screen.queryByText("alpha one")).toBeNull();
    expect(screen.getByRole("button", { name: "Find" })).toBeInTheDocument();
  });
  // workspace Task 7 review fix
  it("3. a draft stays with its session: the other agent's box is empty", async () => {
    mockMatchMedia(true);
    const { calls } = renderApp(<App />, { route: "/workspace/s/r_1", routes: ROUTES });
    await screen.findByText("alpha one");
    await userEvent.type(screen.getByRole("textbox", { name: "Message the build agent" }), "for the first");
    await toSecond();
    const box = screen.getByRole("textbox", { name: "Message the build agent" });
    expect(box).toHaveValue("");
    await userEvent.type(box, "{Enter}");
    expect(calls.filter((c) => c.method === "POST" && c.path.includes("/send"))).toEqual([]);
  });
  // end workspace Task 7 review fix
  // workspace Task 8 review fix: the worktree panel is keyed by worktree
  it("4. another worktree starts on its own Changes tab", async () => {
    mockMatchMedia(true);
    const detail = { branch: "sb/t", base: null, ahead: 0, behind: 0, files: [], total: 0, commits: [], pr: null, error: null };
    renderApp(<App />, {
      route: "/workspace/w/t_1",
      routes: { ...ROUTES, "GET /api/worktrees/detail": () => json(detail) },
    });
    await userEvent.click(await screen.findByRole("tab", { name: /Commits/ }));
    expect(screen.getByRole("tab", { name: /Commits/ })).toHaveAttribute("aria-selected", "true");
    await userEvent.click(screen.getByRole("treeitem", { name: /^Second/ }).querySelector(".ws-row") as HTMLElement);
    expect(await screen.findByRole("heading", { level: 1, name: "Second" })).toBeInTheDocument();
    expect(await screen.findByRole("tab", { name: /Changes/ })).toHaveAttribute("aria-selected", "true");
  });
  // end workspace Task 8 review fix
});

// workspace Task 9: a file:line link lands on the worktree's file view.
// Ways it can fail: the link's file and line not read from the URL; the
// panel shown instead of the file; Back not returning to the panel.
describe("a file:line link", () => {
  it("opens the file at its line; Back returns to the panel", async () => {
    mockMatchMedia(true);
    Element.prototype.scrollIntoView = vi.fn();
    const { calls } = renderApp(<App />, {
      route: "/workspace/w/t_1?file=src%2Fa.py&line=3",
      routes: {
        ...ROUTES,
        "GET /api/worktrees/file": () =>
          json({ path: "src/a.py", text: "a\nb\nc\nd", start_line: 1, line: 3, total_lines: 4 }),
        "GET /api/worktrees/detail": () =>
          json({ branch: "sb/t_1", base: null, ahead: 0, behind: 0, files: [], total: 0, commits: [], pr: null, error: null }),
      },
    });
    const code = await screen.findByLabelText("src/a.py");
    expect(code.querySelector("[aria-current='true']")).toHaveAttribute("data-line", "3");
    const asked = calls.find((c) => c.path.startsWith("/api/worktrees/file"))!;
    expect(new URL(asked.path, "http://localhost").searchParams.get("line")).toBe("3");
    await userEvent.click(screen.getByRole("button", { name: "Back to the worktree" }));
    expect(await screen.findByRole("tablist", { name: "Worktree" })).toBeInTheDocument();
    expect(screen.queryByLabelText("src/a.py")).toBeNull();
  });
});
// end workspace Task 9

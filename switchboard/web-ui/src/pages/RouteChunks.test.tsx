/*
 * 083 F1: route chunks and long lists.
 *
 * Ways it can fail, written before the code:
 * 1. a lazy route never renders its page (a chunk that is not awaited, a
 *    Suspense with no boundary above it);
 * 2. the loading skeleton flashes at once (it must wait 200 ms);
 * 3. a list of 500 rows renders 500 nodes (the DOM and the first paint grow
 *    with the data);
 * 4. a list of 100 rows or fewer is cut (virtual only past 100);
 * 5. the Worktrees table, the Agents list or the Activity feed keep
 *    rendering every row.
 */
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { ChunkErrorBoundary } from "../components/ChunkErrorBoundary";
import { RouteFallback } from "../components/RouteFallback";
import { taskRow, tasks } from "../test/fixtures";
import { json, mockMatchMedia, renderApp } from "../test/utils";

const many = (n: number) =>
  Array.from({ length: n }, (_, i) =>
    taskRow({ task: { ...tasks.building, id: `t_${i}`, title: `Task number ${i}`, short_title: `Task number ${i}` }, section: "needs_you" }),
  );

describe("route chunks", () => {
  it("a lazy route renders its page once the chunk loads", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/worktrees", routes: { "GET /api/worktrees": () => json({ rows: [], total_bytes: 0 }) } });
    expect(await screen.findByRole("heading", { level: 1, name: "Worktrees" })).toBeInTheDocument();
  });

  it("the skeleton waits 200 ms", () => {
    vi.useFakeTimers();
    render(<RouteFallback />);
    expect(screen.queryByRole("status")).toBeNull();
    act(() => void vi.advanceTimersByTime(199));
    expect(screen.queryByRole("status")).toBeNull();
    act(() => void vi.advanceTimersByTime(1));
    expect(screen.getByRole("status", { name: "Loading page" })).toBeInTheDocument();
  });
});

describe("long lists", () => {
  it("Tasks: 500 rows render at most 60 row nodes", async () => {
    mockMatchMedia(true);
    const { container } = renderApp(<App />, { route: "/tasks", taskRows: many(500) });
    await screen.findByText("Task number 0");
    const nodes = container.querySelectorAll("[data-task]").length;
    expect(nodes).toBeGreaterThan(0);
    expect(nodes).toBeLessThanOrEqual(60);
  });

  it("Tasks: 100 rows all render", async () => {
    mockMatchMedia(true);
    const { container } = renderApp(<App />, { route: "/tasks", taskRows: many(100) });
    await screen.findByText("Task number 99");
    expect(container.querySelectorAll("[data-task]").length).toBe(100);
  });

  it("Worktrees: 300 rows render at most 60 table rows", async () => {
    mockMatchMedia(true);
    const rows = Array.from({ length: 300 }, (_, i) => ({
      path: `/w/app/t_${i}`, repo: "app", branch: `sb/t_${i}`, task_id: `t_${i}`, task_title: `Work ${i}`,
      task_status: "active", kind: "task", dot: "neutral", state: "Idle", age_seconds: 60, disk_bytes: 1000,
      dirty: false, live_run: false, can_clean: true,
    }));
    const { container } = renderApp(<App />, {
      route: "/worktrees",
      routes: { "GET /api/worktrees": () => json({ rows, total_bytes: 300000 }) },
    });
    await screen.findByText("Work 0");
    expect(container.querySelectorAll("tbody tr[data-kind]").length).toBeLessThanOrEqual(60);
  });

  it("Agents: 300 rows render at most 60 links", async () => {
    mockMatchMedia(true);
    const agents = Array.from({ length: 300 }, (_, i) => ({
      id: `r_${i}`, source: "run", role: "agent · build", label: `Agent ${i}`, repo: "app", task_id: `t_${i}`,
      account: "claude-a", state: "running", started_at: "2026-11-03T10:00:00Z", ended_at: null,
      last_line: null, run_id: `r_${i}`, can_steer: true, cost_usd: null,
    }));
    renderApp(<App />, { route: "/agents", routes: { "GET /api/agents": () => json({ agents, short: [] }) } });
    const list = await screen.findByRole("list", { name: "Agents" });
    const n = list.querySelectorAll("a.agent-row").length;
    expect(n).toBeGreaterThan(0);
    expect(n).toBeLessThanOrEqual(60);
  });

  it("Feed: 300 threads render at most 60 rows", async () => {
    mockMatchMedia(true);
    const at = new Date(Date.now() - 120_000).toISOString();
    const threads = Array.from({ length: 300 }, (_, i) => ({
      task_id: `t_${i}`, title: `Thread ${i}`, repo: "app", branch: `sb/t_${i}`, dot: "neutral", running: false,
      unread: false, last_at: at, more: 0,
      entries: [{ id: `at_${i}`, kind: "turn_finished", at, text: "Builder finished its turn", preview: "" }],
    }));
    const { container } = renderApp(<App />, {
      route: "/feed",
      routes: { "GET /api/feed": () => json({ pinned: [], threads, unread: 0, next_before: null }) },
    });
    await screen.findByText("Thread 0");
    const n = container.querySelectorAll("ul.feed-threads > li").length;
    expect(n).toBeGreaterThan(0);
    expect(n).toBeLessThanOrEqual(60);
  });
});

describe("a chunk that fails to load", () => {
  const Boom = ({ message }: { message: string }): never => {
    throw new Error(message);
  };

  it("says the page was updated and offers Reload", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const reload = vi.fn();
    vi.stubGlobal("location", { ...window.location, reload });
    render(
      <ChunkErrorBoundary>
        <Boom message="Failed to fetch dynamically imported module: /app/assets/Tasks-abc.js" />
      </ChunkErrorBoundary>,
    );
    expect(screen.getByRole("alert")).toHaveTextContent("This page was updated. Reload to get the new version.");
    fireEvent.click(screen.getByRole("button", { name: "Reload" }));
    expect(reload).toHaveBeenCalled();
  });

  it("does not hide other errors", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    expect(() =>
      render(
        <ChunkErrorBoundary>
          <Boom message="x is not a function" />
        </ChunkErrorBoundary>,
      ),
    ).toThrow("x is not a function");
  });
});

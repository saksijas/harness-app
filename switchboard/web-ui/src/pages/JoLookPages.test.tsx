// 083 T5: Agents, Tasks, Worktrees and PR reviews in the Jo look.
//
// Ways it can fail, written first:
// 1. a page opens without its StatCard board, or the counts are wrong;
// 2. state is colour alone (no word on the Badge);
// 3. a filter that matches nothing leaves a bare line, or "Clear filters" loses
//    the rest of the page;
// 4. an error has no Retry, or Retry does not ask again;
// 5. the board is in the way of the empty state (it shows with nothing to count).
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Link } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { taskRow, tasks } from "../test/fixtures";
import { json, mockMatchMedia, renderApp } from "../test/utils";

const agent = (over: Record<string, unknown>) => ({
  id: "r_1", source: "run", role: "agent · build", label: "Fix login", repo: "app", task_id: "t_1",
  account: "claude-a", state: "running", started_at: "2026-11-03T10:00:00Z", ended_at: null,
  last_line: null, run_id: "r_1", can_steer: true, cost_usd: null, ...over,
});
const stat = (label: string) => screen.getByText(label, { selector: ".ui-stat-label span" }).closest(".ui-stat") as HTMLElement;
const valueOf = (label: string) => within(stat(label)).getByText(/^\S+/, { selector: ".ui-stat-value" }).textContent;

describe("Agents (083 T5)", () => {
  const agents = [
    agent({ id: "a1" }),
    agent({ id: "a2", state: "waiting", label: "Needs input" }),
    agent({ id: "a3", state: "failed", label: "Broke" }),
    agent({ id: "a4", state: "ended", label: "Done one" }),
  ];
  it("opens with counts, and a state is a Badge with its word", async () => {
    renderApp(<App />, { route: "/agents", routes: { "GET /api/agents": () => json({ agents, short: [] }) } });
    await screen.findByRole("list", { name: "Agents" });
    expect(valueOf("Live")).toBe("2");
    expect(valueOf("Needs you")).toBe("1");
    expect(valueOf("Failed")).toBe("1");
    expect(valueOf("All agents")).toBe("4");
    const row = screen.getByText("Broke").closest("a") as HTMLElement;
    expect(row.querySelector(".ui-badge")).toHaveAttribute("data-tone", "danger");
    expect(within(row).getByText("Failed")).toBeInTheDocument();
  });
  it("a filter with no match says so and Clear filters brings the list back", async () => {
    renderApp(<App />, { route: "/agents?repo=nope", routes: { "GET /api/agents": () => json({ agents, short: [] }) } });
    expect(await screen.findByRole("heading", { name: "No agents match." })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(await screen.findByRole("list", { name: "Agents" })).toBeInTheDocument();
  });
  it("an error offers Retry, which asks again", async () => {
    let n = 0;
    const { calls } = renderApp(<App />, {
      route: "/agents",
      routes: { "GET /api/agents": () => (n++ === 0 ? json({ detail: "down" }, 500) : json({ agents, short: [] })) },
    });
    await userEvent.click(await screen.findByRole("button", { name: /retry/i }));
    expect(await screen.findByRole("list", { name: "Agents" })).toBeInTheDocument();
    expect(calls.filter((c) => c.path === "/api/agents").length).toBeGreaterThan(1);
  });
});

describe("Tasks (083 T5)", () => {
  const rows = [
    taskRow({ task: tasks.gate, section: "needs_you" }),
    taskRow({ task: tasks.building, section: "moving" }),
    taskRow({ task: tasks.capacity, section: "snoozed", snoozed_until: "2026-10-01T20:00:00+00:00" }),
    taskRow({ task: tasks.merged, section: "done" }),
  ];
  it("opens with a board of the four sections", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/tasks", taskRows: rows, routes: { "GET /api/pr-watches": () => json([]) } });
    await screen.findByRole("heading", { level: 1, name: "Tasks" });
    await screen.findByRole("region", { name: "Needs you" });
    for (const l of ["Needs you", "Moving", "Snoozed", "Done"]) expect(valueOf(l)).toBe("1");
  });
  it("no match shows an EmptyState; Clear filters resets the search box", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/tasks", taskRows: rows, routes: { "GET /api/pr-watches": () => json([]) } });
    const box = await screen.findByRole("searchbox", { name: "Search tasks" });
    await userEvent.type(box, "zzzz");
    expect(await screen.findByRole("heading", { name: "No tasks match." })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(box).toHaveValue("");
    expect(await screen.findByRole("region", { name: "Needs you" })).toBeInTheDocument();
  });
  it("?view=snoozed (a Home card link) scrolls to that section; working opens Moving on a phone", async () => {
    const scrolled: string[] = [];
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled.push(this.id);
    };
    mockMatchMedia(false);
    const first = renderApp(<App />, { route: "/tasks?view=snoozed", taskRows: rows, routes: { "GET /api/pr-watches": () => json([]) } });
    await screen.findByRole("region", { name: "Snoozed" });
    await vi.waitFor(() => expect(scrolled).toContain("tasks-snoozed"));
    first.unmount();
    renderApp(<App />, { route: "/tasks?view=working", taskRows: rows, routes: { "GET /api/pr-watches": () => json([]) } });
    expect(await screen.findByRole("button", { name: /Moving/ })).toHaveAttribute("aria-expanded", "true");
    await vi.waitFor(() => expect(scrolled).toContain("tasks-moving"));
  });
  it("?view=done and ?view=needs-you scroll to their sections; an unknown or inherited name scrolls nowhere", async () => {
    const scrolled: string[] = [];
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled.push(this.id);
    };
    mockMatchMedia(true);
    for (const [view, id] of [["done", "tasks-done"], ["needs-you", "tasks-needs_you"]] as const) {
      scrolled.length = 0;
      const r = renderApp(<App />, { route: `/tasks?view=${view}`, taskRows: rows, routes: { "GET /api/pr-watches": () => json([]) } });
      await screen.findByRole("region", { name: "Snoozed" });
      await vi.waitFor(() => expect(scrolled).toEqual([id]));
      r.unmount();
    }
    for (const view of ["bogus", "constructor", "toString"]) {
      scrolled.length = 0;
      const r = renderApp(<App />, { route: `/tasks?view=${view}`, taskRows: rows, routes: { "GET /api/pr-watches": () => json([]) } });
      await screen.findByRole("region", { name: "Snoozed" });
      await new Promise((go) => setTimeout(go, 30));
      expect(scrolled).toEqual([]);
      r.unmount();
    }
  });
  it("?view changing while the page is mounted scrolls again", async () => {
    const scrolled: string[] = [];
    Element.prototype.scrollIntoView = function (this: Element) {
      scrolled.push(this.id);
    };
    mockMatchMedia(true);
    renderApp(
      <>
        <App />
        <Link to="/tasks?view=done">to done</Link>
      </>,
      { route: "/tasks?view=snoozed", taskRows: rows, routes: { "GET /api/pr-watches": () => json([]) } },
    );
    await vi.waitFor(() => expect(scrolled).toEqual(["tasks-snoozed"]));
    await userEvent.click(screen.getByRole("link", { name: "to done" }));
    await vi.waitFor(() => expect(scrolled).toEqual(["tasks-snoozed", "tasks-done"]));
  });
  it("has no board while there are no tasks", async () => {
    mockMatchMedia(true);
    renderApp(<App />, { route: "/tasks", taskRows: [], routes: { "GET /api/pr-watches": () => json([]) } });
    expect(await screen.findByRole("heading", { name: "No tasks yet." })).toBeInTheDocument();
    expect(document.querySelector(".ui-board")).toBeNull();
  });
});

describe("Worktrees (083 T5)", () => {
  const wt = (over: object) => ({
    path: "/w/a", repo: "app", branch: "sb/a", task_id: "t_1", task_title: "One", task_status: "active", kind: "task",
    dot: "neutral", state: "Idle", age_seconds: 60, disk_bytes: 1000, dirty: false, live_run: false, can_clean: true, ...over,
  });
  it("opens with a board; the state is a Badge with its word", async () => {
    mockMatchMedia(true);
    renderApp(<App />, {
      route: "/worktrees",
      routes: {
        "GET /api/worktrees": () =>
          json({ rows: [wt({}), wt({ path: "/w/b", task_id: "t_2", task_title: "Two", dirty: true, dot: "working", state: "Working" }), wt({ path: "/w/c", task_id: "t_3", task_title: "Three", kind: "leftover", dirty: null })], total_bytes: 3000 }),
      },
    });
    await screen.findByText("Two");
    expect(valueOf("Worktrees")).toBe("3");
    expect(valueOf("On disk")).toBe("3.0 KB");
    expect(valueOf("Dirty")).toBe("1");
    expect(valueOf("Leftover")).toBe("1");
    const row = screen.getByText("Two").closest("tr") as HTMLElement;
    expect(within(row).getByText("Working").closest(".ui-badge")).toHaveAttribute("data-tone", "working");
  });
  it("an error offers Retry", async () => {
    mockMatchMedia(true);
    let n = 0;
    renderApp(<App />, {
      route: "/worktrees",
      routes: { "GET /api/worktrees": () => (n++ === 0 ? json({ detail: "down" }, 500) : json({ rows: [wt({})], total_bytes: 1 })) },
    });
    await userEvent.click(await screen.findByRole("button", { name: /retry/i }));
    expect(await screen.findByText("One")).toBeInTheDocument();
  });
});

describe("PR reviews (083 T5)", () => {
  const svc = { running: true, connected: true, last_event_at: null };
  const rev = (over: object) => ({
    id: "p1", repo: "o/a", pr_number: 1, requester_name: "Ana", state: "posted", status: null, findings: 2, blocking: 1,
    profile_id: null, accounts: ["claude-a"], review_url: null, detail: null, created_at: "2026-11-11T10:00:00+00:00", ...over,
  });
  it("opens with a board, and a state is a Badge with its word and tone", async () => {
    renderApp(<App />, {
      route: "/pr-reviews",
      routes: {
        "GET /api/pr-reviews": () =>
          json({ enabled: true, configured: true, service: svc, items: [rev({}), rev({ id: "p2", pr_number: 2, state: "failed", blocking: 2 })] }),
      },
    });
    await screen.findByRole("list", { name: "PR reviews" });
    expect(valueOf("Reviews")).toBe("2");
    expect(valueOf("Posted")).toBe("1");
    expect(valueOf("Blocking findings")).toBe("3");
    expect(valueOf("Failed")).toBe("1");
    const row = screen.getByText("o/a#2").closest("li") as HTMLElement;
    expect(within(row).getByText("failed").closest(".ui-badge")).toHaveAttribute("data-tone", "danger");
  });
  it("an error offers Retry", async () => {
    let n = 0;
    renderApp(<App />, {
      route: "/pr-reviews",
      routes: { "GET /api/pr-reviews": () => (n++ === 0 ? json({ detail: "down" }, 500) : json({ enabled: true, configured: true, service: svc, items: [rev({})] })) },
    });
    await userEvent.click(await screen.findByRole("button", { name: /retry/i }));
    expect(await screen.findByRole("list", { name: "PR reviews" })).toBeInTheDocument();
  });
});

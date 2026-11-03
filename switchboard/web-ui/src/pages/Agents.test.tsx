// 048 Task 5 (spec 2026-11-03-048-050 §3.6; plan P1): the All agents tab.
//
// Ways it can fail, written first:
// 1. /agents does not open All agents (or opens Tasks), or an agent row does
//    not link to its view;
// 2. ended agents come before live ones;
// 3. a filter is not kept in the URL, or does not narrow the list;
// 4. short runs are listed with the agents, or their fold is open by default.
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { App } from "../App";
import { json, renderApp } from "../test/utils";

const agent = (over: Record<string, unknown>) => ({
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
  last_line: "Running the tests",
  run_id: "r_1",
  can_steer: true,
  cost_usd: null,
  ...over,
});

const list = {
  agents: [
    agent({ id: "r_old", label: "Old review", role: "agent · review", state: "ended", started_at: "2026-11-03T11:00:00Z" }),
    agent({ id: "r_1" }),
    agent({ id: "ag_chat", source: "session", role: "orchestrator", label: "Orchestrator chat", repo: null, run_id: null, can_steer: false, started_at: "2026-11-02T10:00:00Z" }),
    agent({ id: "r_h", role: "helper · test", label: "Check tests", repo: "web", state: "waiting" }),
  ],
  short: [agent({ id: "ag_j", source: "session", role: "judge", label: "PR judge octo/app#7", state: "ended", run_id: null })],
};

const routes = { "GET /api/agents": () => json(list) };

describe("All agents", () => {
  it("lists every agent, live first, each linking to its view", async () => {
    renderApp(<App />, { route: "/agents", routes });
    expect(await screen.findByRole("heading", { level: 1, name: "All agents" })).toBeInTheDocument();
    const rows = within(await screen.findByRole("list", { name: "Agents" })).getAllByRole("link");
    expect(rows.map((r) => r.getAttribute("href"))).toEqual(["/agents/r_1", "/agents/r_h", "/agents/ag_chat", "/agents/r_old"]);
    expect(rows[0]).toHaveTextContent("Agent · build");
    expect(rows[0]).toHaveTextContent("Fix login");
    expect(rows[0]).toHaveTextContent("Running the tests");
    expect(rows[0]).toHaveTextContent("app · claude-a");
  });

  it("folds short runs, closed", async () => {
    renderApp(<App />, { route: "/agents", routes });
    const fold = (await screen.findByText("Short runs (1)")).closest("details")!;
    expect(fold).not.toHaveAttribute("open");
    expect(within(screen.getByRole("list", { name: "Agents" })).queryByText(/PR judge/)).toBeNull();
    expect(within(fold).getByText("PR judge octo/app#7")).toBeInTheDocument();
  });

  it("keeps the filters in the URL", async () => {
    const { router } = renderApp(<App />, { route: "/agents", routes });
    await screen.findByRole("list", { name: "Agents" });
    await userEvent.click(screen.getByRole("button", { name: "Helper" }));
    expect(router.location.search).toBe("?role=helper");
    expect(within(screen.getByRole("list", { name: "Agents" })).getAllByRole("link")).toHaveLength(1);
    await userEvent.click(screen.getByRole("button", { name: "Helper" }));
    await userEvent.click(screen.getByRole("button", { name: "Ended" }));
    expect(router.location.search).toBe("?state=ended");
    expect(within(screen.getByRole("list", { name: "Agents" })).getAllByRole("link").map((a) => a.textContent)).toEqual([
      expect.stringContaining("Old review"),
    ]);
  });

  it("reads the filters from the URL", async () => {
    renderApp(<App />, { route: "/agents?repo=web", routes });
    await screen.findByRole("list", { name: "Agents" });
    expect(screen.getByRole("combobox", { name: "Repository" })).toHaveValue("web");
    expect(within(screen.getByRole("list", { name: "Agents" })).getAllByRole("link")).toHaveLength(1);
  });
});

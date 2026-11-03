// 048 Task 5 (spec §3.6, §8 vitest): the Agents list's pure pieces.
import { describe, expect, it } from "vitest";
import { type AgentFilters, type AgentStateWord, filtersFrom, isLive, matches, roleChip, roleFamily, searchOf, sortAgents } from "./agents";

type R = { id: string; role: string; repo: string | null; state: AgentStateWord; started_at: string };
const row = (over: Partial<R> = {}): R => ({
  id: "r_1",
  role: "agent · build",
  repo: "app",
  state: "running",
  started_at: "2026-11-03T10:00:00Z",
  ...over,
});

describe("role chip", () => {
  it("names the family and keeps the detail", () => {
    expect(roleChip("agent · build")).toEqual({ text: "Agent · build", family: "agent" });
    expect(roleChip("helper · review")).toEqual({ text: "Helper · review", family: "helper" });
    expect(roleChip("task · code")).toEqual({ text: "Task · code", family: "task" });
    expect(roleChip("stack review")).toEqual({ text: "Stack review", family: "stack review" });
    expect(roleChip("jam")).toEqual({ text: "Jam", family: "jam" });
    expect(roleChip("orchestrator")).toEqual({ text: "Orchestrator", family: "orchestrator" });
    expect(roleChip("judge")).toEqual({ text: "PR judge", family: "judge" });
    expect(roleChip("labeller")).toEqual({ text: "Labeller", family: "labeller" });
    expect(roleChip("ask")).toEqual({ text: "Ask", family: "ask" });
  });
  it("families", () => {
    expect(roleFamily("agent · review")).toBe("agent");
    expect(roleFamily("stack review")).toBe("stack review");
  });
});

describe("filters", () => {
  it("round-trip through the URL query", () => {
    const f: AgentFilters = { role: "agent", repo: "app", state: "live" };
    expect(filtersFrom(new URLSearchParams(searchOf(f)))).toEqual(f);
    expect(searchOf({ role: null, repo: null, state: null })).toBe("");
    expect(filtersFrom(new URLSearchParams("state=bogus&role="))).toEqual({ role: null, repo: null, state: null });
  });
  it("match by family, repo and state group", () => {
    expect(matches(row(), { role: "agent", repo: null, state: null })).toBe(true);
    expect(matches(row(), { role: "helper", repo: null, state: null })).toBe(false);
    expect(matches(row(), { role: null, repo: "other", state: null })).toBe(false);
    expect(matches(row(), { role: null, repo: null, state: "live" })).toBe(true);
    expect(matches(row({ state: "waiting" }), { role: null, repo: null, state: "needs" })).toBe(true);
    expect(matches(row({ state: "ended" }), { role: null, repo: null, state: "live" })).toBe(false);
    expect(matches(row({ state: "failed" }), { role: null, repo: null, state: "failed" })).toBe(true);
  });
});

describe("order", () => {
  it("live first, then newest", () => {
    const rows = [
      row({ id: "old-ended", state: "ended", started_at: "2026-11-03T09:00:00Z" }),
      row({ id: "new-ended", state: "failed", started_at: "2026-11-03T12:00:00Z" }),
      row({ id: "old-live", state: "idle", started_at: "2026-11-01T09:00:00Z" }),
      row({ id: "new-live", state: "running", started_at: "2026-11-03T11:00:00Z" }),
    ];
    expect(sortAgents(rows).map((r) => r.id)).toEqual(["new-live", "old-live", "new-ended", "old-ended"]);
    expect(isLive("quiet")).toBe(true);
    expect(isLive("ended")).toBe(false);
  });
});

import { describe, expect, it } from "vitest";
import { groupSteps } from "./steps";
import type { ApiEvent } from "../api/types";

let id = 0;
const ev = (kind: string, group: string | null, text = kind, data: Record<string, unknown> = {}): ApiEvent => ({
  id: ++id, at: "2026-10-08T00:00:00Z", subject_type: "run", subject_id: "r_1", kind: "run.tool", data,
  step: { kind, icon: "x", text, group, resets_at: null },
});

describe("groupSteps (repolish Task 10)", () => {
  it("collapses consecutive grouped tools with counts in fixed order", () => {
    const list = [ev("narration", null, "Audit first."), ev("tool", "read"), ev("tool", "run"), ev("tool", "read"), ev("tool", "edit"), ev("narration", null)];
    const { entries } = groupSteps(list, { live: false });
    expect(entries.map((e) => e.type)).toEqual(["single", "group", "single"]);
    const g = entries[1]!;
    expect(g.type === "group" && g.summary).toBe("Edited 1 file · ran 1 command · +2 more");
  });
  it("puts unknown tools last and pluralises them", () => {
    const { entries } = groupSteps([ev("tool", "tool"), ev("tool", "web"), ev("tool", "tool")], { live: false });
    const g = entries[0]!;
    expect(g.type === "group" && g.summary).toBe("Visited 1 page · used 2 tools");
  });
  it("keeps a group whole across two pages", () => {
    const older = [ev("tool", "read"), ev("tool", "read")];
    const newer = [ev("tool", "read"), ev("narration", null)];
    const { entries } = groupSteps([...older, ...newer], { live: false });
    const g = entries[0]!;
    expect(g.type === "group" && g.events).toHaveLength(3);
  });
  it("live: the last step stands alone", () => {
    const { entries } = groupSteps([ev("tool", "read"), ev("tool", "read"), ev("tool", "run")], { live: true });
    expect(entries.map((e) => e.type)).toEqual(["group", "single"]);
  });
  it("hidden steps are counted, not shown", () => {
    const { entries, hidden } = groupSteps([ev("hidden", null), ev("tool", "read"), ev("hidden", null)], { live: false });
    expect(entries).toHaveLength(1);
    expect(hidden).toBe(2);
  });
  it("a single grouped tool is not a group", () => {
    const { entries } = groupSteps([ev("tool", "read")], { live: false });
    expect(entries[0]!.type).toBe("single");
  });
  it("an event without a step stands alone", () => {
    const bare = { ...ev("tool", "read"), step: null };
    expect(groupSteps([bare], { live: false }).entries[0]!.type).toBe("single");
  });
});

// P2e Task 8 (U12): a group names at most two categories, edit and run first,
// then "+N more" (the steps left out); failures are counted apart, never as successes.
const fail = (group: string) => ev("tool", group, "tool", { is_error: true });
const only = (list: ApiEvent[]) => {
  const g = groupSteps(list, { live: false }).entries[0]!;
  if (g.type !== "group") throw new Error("not a group");
  return g;
};

describe("group summary (P2e Task 8)", () => {
  const table: [string, ApiEvent[], string][] = [
    ["edit and run lead whatever came first", [ev("tool", "read"), ev("tool", "read"), ev("tool", "run"), ev("tool", "edit")], "Edited 1 file · ran 1 command · +2 more"],
    ["two categories name both, no tail", [ev("tool", "run"), ev("tool", "edit"), ev("tool", "edit")], "Edited 2 files · ran 1 command"],
    ["one category", [ev("tool", "read"), ev("tool", "read")], "Read 2 files"],
    ["without edit or run, the next two in order", [ev("tool", "web"), ev("tool", "search"), ev("tool", "read"), ev("tool", "read")], "Read 2 files · searched 1 time · +1 more"],
    ["every omitted step counts in the tail", [ev("tool", "edit"), ev("tool", "run"), ev("tool", "read"), ev("tool", "web"), ev("tool", "web"), ev("tool", "tool")], "Edited 1 file · ran 1 command · +4 more"],
  ];
  it.each(table)("%s", (_name, list, summary) => {
    expect(only(list).summary).toBe(summary);
  });

  it("a failed step is not counted in its category; it shows as the failed tail", () => {
    const g = only([ev("tool", "edit"), fail("edit"), ev("tool", "run")]);
    expect(g.summary).toBe("Edited 1 file · ran 1 command");
    expect(g.failed).toBe(1);
  });
  it("all failed: no successes are claimed", () => {
    const g = only([fail("run"), fail("edit")]);
    expect(g.summary).toBe("");
    expect(g.failed).toBe(2);
  });
  it("failure is read from is_error, ok:false or failed:true, and nothing else", () => {
    const g = only([
      ev("tool", "run", "t", { ok: false }),
      ev("tool", "run", "t", { failed: true }),
      ev("tool", "run", "t", { is_error: "no" }),
      ev("tool", "run", "t", { ok: true }),
    ]);
    expect(g.failed).toBe(2);
    expect(g.summary).toBe("Ran 2 commands");
  });
  it("a group without failures reports none", () => {
    expect(only([ev("tool", "read"), ev("tool", "read")]).failed).toBe(0);
  });
});

// P2e Task 8 fix round 1 (R9)
describe("failures from tool results (P2e Task 8 fix round 1)", () => {
  const withId = (group: string, tool_id: string) => ev("tool", group, "tool", { tool_id });
  const result = (tool_id: string, is_error: boolean) => ({ ...ev("hidden", null, "x", { tool_id, is_error }), kind: "run.runtime.tool_result" });

  it("+N more counts only steps that did not fail", () => {
    // edit, run, read x2 succeed; a failed web step is the tail, not a '+1 more'
    const g = only([ev("tool", "edit"), ev("tool", "run"), ev("tool", "read"), ev("tool", "read"), fail("web")]);
    expect(g.summary).toBe("Edited 1 file · ran 1 command · +2 more");
    expect(g.failed).toBe(1);
  });
  it("a result event marks its row failed, whichever came first on the page", () => {
    const g = only([withId("run", "a"), withId("run", "b"), result("b", true), result("a", false)]);
    expect(g.failed).toBe(1);
    expect(g.summary).toBe("Ran 1 command");
  });
  it("tool results are not counted as routine events hidden", () => {
    const { hidden } = groupSteps([withId("run", "a"), result("a", false), ev("hidden", null)], { live: false });
    expect(hidden).toBe(1);
  });
  it("a result for no row on the page changes nothing", () => {
    expect(only([withId("run", "a"), withId("run", "b"), result("zzz", true)]).failed).toBe(0);
  });
});

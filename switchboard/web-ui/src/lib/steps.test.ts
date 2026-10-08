import { describe, expect, it } from "vitest";
import { groupSteps } from "./steps";
import type { ApiEvent } from "../api/types";

let id = 0;
const ev = (kind: string, group: string | null, text = kind): ApiEvent => ({
  id: ++id, at: "2026-10-08T00:00:00Z", subject_type: "run", subject_id: "r_1", kind: "run.tool", data: {},
  step: { kind, icon: "x", text, group, resets_at: null },
});

describe("groupSteps (repolish Task 10)", () => {
  it("collapses consecutive grouped tools with counts in fixed order", () => {
    const list = [ev("narration", null, "Audit first."), ev("tool", "read"), ev("tool", "run"), ev("tool", "read"), ev("tool", "edit"), ev("narration", null)];
    const { entries } = groupSteps(list, { live: false });
    expect(entries.map((e) => e.type)).toEqual(["single", "group", "single"]);
    const g = entries[1]!;
    expect(g.type === "group" && g.summary).toBe("Read 2 files · edited 1 file · ran 1 command");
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

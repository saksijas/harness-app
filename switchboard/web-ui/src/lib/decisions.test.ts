// P2e Task 6: which open decision docks above the input.
// Failure modes written first:
// 1. the newest decision docks instead of the oldest;
// 2. answered or informational items are counted in "1 of N";
// 3. ties or unordered input make the dock flicker between two items.
import { describe, expect, it } from "vitest";
import { dockOf, openDecisions } from "./decisions";

const d = (key: string, at: string, open = true) => ({ key, at, open });

describe("docking order", () => {
  it("docks the oldest open decision, whatever order they arrive in", () => {
    const dock = dockOf([d("b", "2026-10-14T10:05:00Z"), d("a", "2026-10-14T10:00:00Z"), d("c", "2026-10-14T10:09:00Z")]);
    expect(dock.current?.key).toBe("a");
    expect(dock.total).toBe(3);
  });
  it("skips answered items and counts only open ones", () => {
    const dock = dockOf([d("a", "2026-10-14T10:00:00Z", false), d("b", "2026-10-14T10:05:00Z"), d("c", "2026-10-14T10:09:00Z")]);
    expect(dock.current?.key).toBe("b");
    expect(dock.total).toBe(2);
  });
  it("answering the docked one makes the counter 1 of 1", () => {
    const before = [d("a", "2026-10-14T10:00:00Z"), d("b", "2026-10-14T10:05:00Z")];
    expect(dockOf(before).total).toBe(2);
    const after = [d("a", "2026-10-14T10:00:00Z", false), before[1]!];
    expect(dockOf(after)).toMatchObject({ total: 1, current: { key: "b" } });
  });
  it("nothing open means nothing docked", () => {
    expect(dockOf([d("a", "2026-10-14T10:00:00Z", false)])).toEqual({ current: null, total: 0 });
    expect(dockOf([])).toEqual({ current: null, total: 0 });
  });
  it("equal times keep arrival order, so the dock does not flicker", () => {
    const list = [d("x", "2026-10-14T10:00:00Z"), d("y", "2026-10-14T10:00:00Z")];
    expect(openDecisions(list).map((e) => e.key)).toEqual(["x", "y"]);
  });
});

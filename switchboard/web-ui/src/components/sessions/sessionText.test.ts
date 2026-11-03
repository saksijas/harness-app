// 051 Task 4 (spec 2026-11-03-051 §8, §11): the chat sessions sidebar's pure
// pieces.
//
// Ways it can fail, written first:
// 1. a session lands in the wrong day group at a midnight edge, or the groups
//    come out of order (Today, Yesterday, This week, Older), or empty groups
//    show;
// 2. search misses a title in another case, or archived sessions mix with
//    the active ones;
// 3. an empty title shows as a blank row instead of "New session", or a long
//    one is not cut;
// 4. the dot (the session Telegram talks to) shows on a session that is not
//    current, or on an archived one.
import { describe, expect, test } from "vitest";
import { displayTitle, groupByDay, isCurrentDot } from "./sessionText";

type Row = { id: string; title: string; last_at: string; archived_at: string | null; current: boolean };

const row = (id: string, last_at: string, extra: Partial<Row> = {}): Row => ({
  id,
  title: id,
  last_at,
  archived_at: null,
  current: false,
  ...extra,
});

// Wednesday 2026-11-04 10:00 local time
const now = new Date(2026, 10, 4, 10, 0);
const local = (d: number, h: number, m = 0) => new Date(2026, 10, d, h, m).toISOString();

describe("groupByDay", () => {
  // "This week" is the last seven days counting today (from local midnight).
  test("Today, Yesterday, This week, Older at the local midnight edges", () => {
    const rows = [
      row("today-early", local(4, 0, 0)),
      row("yesterday-late", local(3, 23, 59)),
      row("yesterday-early", local(3, 0, 0)),
      row("monday", local(2, 9)),
      row("six-days", new Date(2026, 9, 29, 0, 0).toISOString()),
      row("eight-days", new Date(2026, 9, 28, 23, 59).toISOString()),
    ];
    const g = groupByDay(rows, now, "");
    expect(g.groups.map((x) => [x.label, x.rows.map((r) => r.id)])).toEqual([
      ["Today", ["today-early"]],
      ["Yesterday", ["yesterday-late", "yesterday-early"]],
      ["This week", ["monday", "six-days"]],
      ["Older", ["eight-days"]],
    ]);
    expect(g.archived).toEqual([]);
  });

  test("empty groups are left out and the order of rows is kept", () => {
    const g = groupByDay([row("b", local(4, 9)), row("a", local(4, 8))], now, "");
    expect(g.groups.map((x) => x.label)).toEqual(["Today"]);
    expect(g.groups[0]!.rows.map((r) => r.id)).toEqual(["b", "a"]);
  });

  test("search is over titles, any case; archived ones are apart", () => {
    const rows = [
      row("x", local(4, 9), { title: "Release PLAN" }),
      row("y", local(4, 8), { title: "Other" }),
      row("z", local(1, 8), { title: "old release", archived_at: local(2, 1) }),
    ];
    const g = groupByDay(rows, now, "  release ");
    expect(g.groups.flatMap((x) => x.rows.map((r) => r.id))).toEqual(["x"]);
    expect(g.archived.map((r) => r.id)).toEqual(["z"]);
    expect(groupByDay(rows, now, "").archived.map((r) => r.id)).toEqual(["z"]);
  });

  test("an empty title is found by searching for New session", () => {
    const g = groupByDay([row("n", local(4, 9), { title: "" })], now, "new sess");
    expect(g.groups[0]!.rows.map((r) => r.id)).toEqual(["n"]);
  });
});

describe("displayTitle", () => {
  test("an empty title reads New session; a long one is cut to 60", () => {
    expect(displayTitle("")).toBe("New session");
    expect(displayTitle("   ")).toBe("New session");
    expect(displayTitle("Plan the release")).toBe("Plan the release");
    const long = "x".repeat(61);
    expect(displayTitle(long)).toBe(`${"x".repeat(59)}…`);
    expect(displayTitle(long).length).toBe(60);
  });
});

describe("isCurrentDot", () => {
  test("only the current, not archived session has the dot", () => {
    expect(isCurrentDot({ current: true, archived_at: null })).toBe(true);
    expect(isCurrentDot({ current: false, archived_at: null })).toBe(false);
    expect(isCurrentDot({ current: true, archived_at: "2026-11-01T00:00:00Z" })).toBe(false);
  });
});

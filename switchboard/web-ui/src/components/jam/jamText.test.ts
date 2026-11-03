// 047 Task 8: the jam UI's pure pieces.
// Failure modes, written before the code (AGENTS.md):
// 1. a diff drops or repeats a line (the last one included), or marks an
//    unchanged line as changed;
// 2. an unformatted draft's chip reads like a publishable one;
// 3. the sidebar loses a jam when grouping by repo, puts an archived jam with
//    the active ones, or its search misses a match in the last line, or is
//    case-sensitive.
import { describe, expect, it } from "vitest";
import { chipText, diffLines, groupJams, type JamRowLike } from "./jamText";

const row = (o: Partial<JamRowLike>): JamRowLike => ({
  jam_id: "j", repo: "app", title: "T", last_line: "", archived_at: null, ...o,
});

describe("chipText", () => {
  it("names kind, version and where it went", () => {
    const base = { kind: "spec", version: 3, status: "draft", unformatted: false };
    expect(chipText(base)).toBe("spec v3");
    expect(chipText({ ...base, status: "published" })).toBe("spec v3 · PR");
    expect(chipText({ ...base, status: "sent" })).toBe("spec v3 · sent");
    expect(chipText({ ...base, kind: "note", unformatted: true })).toBe("note v3 · could not format");
  });
});

describe("diffLines", () => {
  it("keeps every line once, in order", () => {
    const d = diffLines("a\nb\nc", "a\nB\nc\nd");
    expect(d).toEqual([
      { kind: "same", text: "a" },
      { kind: "del", text: "b" },
      { kind: "add", text: "B" },
      { kind: "same", text: "c" },
      { kind: "add", text: "d" },
    ]);
    expect(diffLines("x\ny", "x")).toEqual([
      { kind: "same", text: "x" },
      { kind: "del", text: "y" },
    ]);
    expect(diffLines("same", "same")).toEqual([{ kind: "same", text: "same" }]);
  });
});

describe("groupJams", () => {
  const rows = [
    row({ jam_id: "1", repo: "web", title: "Login flow" }),
    row({ jam_id: "2", repo: "app", title: "Queue", last_line: "Priorities would need a COLUMN" }),
    row({ jam_id: "3", repo: "web", title: "Theme" }),
    row({ jam_id: "4", repo: "app", title: "Old", archived_at: "2026-11-01" }),
  ];
  it("groups by repo in the order of the newest jam, archived apart", () => {
    const g = groupJams(rows, "");
    expect(g.active.map((x) => [x.repo, x.jams.map((j) => j.jam_id)])).toEqual([
      ["web", ["1", "3"]],
      ["app", ["2"]],
    ]);
    expect(g.archived.map((j) => j.jam_id)).toEqual(["4"]);
  });
  it("searches title and last line, any case", () => {
    expect(groupJams(rows, "column").active.flatMap((x) => x.jams.map((j) => j.jam_id))).toEqual(["2"]);
    expect(groupJams(rows, "THEME").active.flatMap((x) => x.jams.map((j) => j.jam_id))).toEqual(["3"]);
    expect(groupJams(rows, "old").archived.map((j) => j.jam_id)).toEqual(["4"]);
  });
});

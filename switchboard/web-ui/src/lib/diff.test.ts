/*
 * workspace Task 6: the diffs of a tool card (spec 2026-10-28-workspace-ui
 * §4): a line diff of an Edit's old and new strings, a Write as all added,
 * a MultiEdit as one diff per edit, and Codex's unified diffs.
 *
 * Ways it can fail, written before the code:
 * 1. an unchanged line shown as removed and added (a wrong diff), or line
 *    numbers that drift after a change;
 * 2. CRLF text diffed as every line changed, or a trailing newline counted
 *    as an extra empty line;
 * 3. a huge input that freezes the page (the diff is unbounded), or one cut
 *    without a note;
 * 4. an Edit, MultiEdit, Write or Codex file change without a diff, or a
 *    tool that is not an edit made into one; a body that is not JSON
 *    crashes;
 * 5. a unified diff's hunk header read as a line, or its numbers wrong.
 */
import { describe, expect, test } from "vitest";
import { DIFF_MAX_LINES, editsOf, lineDiff, parseUnified } from "./diff";

const ops = (d: { lines: { op: string; text: string }[] }) => d.lines.map((l) => (l.op === "@" ? l.text : `${l.op}${l.text}`));

describe("lineDiff (1, 2, 3)", () => {
  test("a changed line in the middle", () => {
    const d = lineDiff("a\nb\nc\n", "a\nB\nc\n");
    expect(ops(d)).toEqual([" a", "-b", "+B", " c"]);
    expect(d).toMatchObject({ added: 1, removed: 1, capped: false });
    expect(d.lines.map((l) => [l.old, l.new])).toEqual([
      [1, 1],
      [2, null],
      [null, 2],
      [3, 3],
    ]);
  });
  test("added and removed blocks keep the numbers right", () => {
    const d = lineDiff("one\ntwo\nthree", "zero\none\nthree\nfour");
    expect(ops(d)).toEqual(["+zero", " one", "-two", " three", "+four"]);
    expect(d.lines.at(-1)).toMatchObject({ old: null, new: 4 });
    expect(d.lines[3]).toMatchObject({ old: 3, new: 3 });
  });
  test("CRLF is the same text as LF", () => {
    expect(ops(lineDiff("a\r\nb\r\n", "a\nb\n"))).toEqual([" a", " b"]);
  });
  test("empty sides", () => {
    expect(ops(lineDiff("", "x\ny"))).toEqual(["+x", "+y"]);
    expect(ops(lineDiff("x", ""))).toEqual(["-x"]);
    expect(lineDiff("", "").lines).toEqual([]);
  });
  test("a huge input is capped, says so, and is fast", () => {
    const big = Array.from({ length: 50_000 }, (_, i) => `line ${i}`).join("\n");
    const other = Array.from({ length: 50_000 }, (_, i) => `row ${i}`).join("\n");
    const started = performance.now();
    const d = lineDiff(big, other);
    expect(performance.now() - started).toBeLessThan(500);
    expect(d.capped).toBe(true);
    expect(d.lines.length).toBeLessThanOrEqual(DIFF_MAX_LINES);
  });
});

describe("parseUnified (5)", () => {
  test("hunks with their numbers", () => {
    const d = parseUnified("--- a/x.py\n+++ b/x.py\n@@ -2,3 +2,3 @@ def f():\n a\n-b\n+B\n c\n");
    expect(ops(d)).toEqual(["@@ -2,3 +2,3 @@ def f():", " a", "-b", "+B", " c"]);
    expect(d.lines[0]!.op).toBe("@");
    expect(d.lines.slice(1).map((l) => [l.old, l.new])).toEqual([
      [2, 2],
      [3, null],
      [null, 3],
      [4, 4],
    ]);
    expect(d).toMatchObject({ added: 1, removed: 1 });
  });

  test("053: git's file headers are not lines, before a hunk or between files", () => {
    const d = parseUnified(
      [
        "diff --git a/src/app.py b/src/app.py",
        "new file mode 100644",
        "index 0000000..1b2c3d4",
        "--- /dev/null",
        "+++ b/src/app.py",
        "@@ -0,0 +1,2 @@",
        "+x = 3",
        "+--- not a header",
        "diff --git a/y.py b/y.py",
        "index 1111111..2222222 100644",
        "--- a/y.py",
        "+++ b/y.py",
        "@@ -1 +1 @@",
        "-a",
        "+b",
        "\\ No newline at end of file",
      ].join("\n"),
    );
    expect(ops(d)).toEqual(["@@ -0,0 +1,2 @@", "+x = 3", "+--- not a header", "@@ -1 +1 @@", "-a", "+b"]);
    expect(d.lines.filter((l) => l.op !== "@").map((l) => [l.old, l.new])).toEqual([
      [null, 1],
      [null, 2],
      [1, null],
      [null, 1],
    ]);
    expect(d).toMatchObject({ added: 3, removed: 1 });
  });
});

describe("editsOf (4)", () => {
  const j = (v: unknown) => JSON.stringify(v);
  test("Edit: one diff of old and new", () => {
    const [edit, ...rest] = editsOf("Edit", j({ file_path: "src/a.py", old_string: "x = 1", new_string: "x = 2" }), null);
    expect(rest).toEqual([]);
    expect(edit!.path).toBe("src/a.py");
    expect(ops(edit!.diff)).toEqual(["-x = 1", "+x = 2"]);
  });
  test("MultiEdit: one diff per edit", () => {
    const got = editsOf("MultiEdit", j({ file_path: "a.ts", edits: [{ old_string: "a", new_string: "b" }, { old_string: "c", new_string: "d" }] }), null);
    expect(got.map((g) => ops(g.diff))).toEqual([["-a", "+b"], ["-c", "+d"]]);
  });
  test("Write: all added", () => {
    const [w] = editsOf("Write", j({ file_path: "plans/x.md", content: "# Plan\n\nsteps\n" }), null);
    expect(ops(w!.diff)).toEqual(["+# Plan", "+", "+steps"]);
  });
  test("a Codex file change: its unified diffs, from the result", () => {
    const result = j({ changes: [{ path: "b.py", kind: { type: "update" }, diff: "@@ -1 +1 @@\n-x\n+y\n" }] });
    const [c] = editsOf("Edit", j({ changes: [{ path: "b.py" }] }), result);
    expect(c!.path).toBe("b.py");
    expect(ops(c!.diff)).toEqual(["@@ -1 +1 @@", "-x", "+y"]);
  });
  test("not an edit, or not JSON: no diff", () => {
    expect(editsOf("Read", j({ file_path: "a" }), null)).toEqual([]);
    expect(editsOf("Edit", "not json", null)).toEqual([]);
    expect(editsOf(null, "", null)).toEqual([]);
  });
});

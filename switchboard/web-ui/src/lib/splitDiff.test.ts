/*
 * 086 T3: a unified diff as side-by-side rows (spec §3, R18).
 *
 * Ways it can fail, written before the code:
 * 1. a removed run and the added run after it are not paired line by line,
 *    or the shorter side is not padded (the sides drift apart);
 * 2. an added run with no removed run before it is paired with the context;
 * 3. a hunk header becomes a line of a side, or line numbers are lost;
 * 4. a huge diff is not cut at DIFF_MAX_LINES rows, or is cut without a note.
 */
import { describe, expect, test } from "vitest";
import { DIFF_MAX_LINES, parseUnified } from "./diff";
import { splitDiff, type SplitRow } from "./splitDiff";

const show = (rows: SplitRow[]) =>
  rows.map((r) =>
    r.kind === "hunk"
      ? r.text
      : `${r.left ? `${r.left.old}${r.left.op}${r.left.text}` : "·"} | ${r.right ? `${r.right.new}${r.right.op}${r.right.text}` : "·"}`,
  );

describe("splitDiff", () => {
  test("pairs a removed run with the added run after it, padding the shorter (1, 3)", () => {
    const d = parseUnified("@@ -1,5 +1,4 @@\n a\n-b\n-c\n-d\n+B\n+C\n e\n");
    expect(show(splitDiff(d).rows)).toEqual([
      "@@ -1,5 +1,4 @@",
      "1 a | 1 a",
      "2-b | 2+B",
      "3-c | 3+C",
      "4-d | ·",
      "5 e | 4 e",
    ]);
  });

  test("more added than removed pads the left side (1)", () => {
    const d = parseUnified("@@ -1,2 +1,3 @@\n-a\n+A\n+A2\n z\n");
    expect(show(splitDiff(d).rows)).toEqual(["@@ -1,2 +1,3 @@", "1-a | 1+A", "· | 2+A2", "2 z | 3 z"]);
  });

  test("an added run alone has an empty left side (2)", () => {
    const d = parseUnified("@@ -1,1 +1,3 @@\n a\n+b\n+c\n");
    expect(show(splitDiff(d).rows)).toEqual(["@@ -1,1 +1,3 @@", "1 a | 1 a", "· | 2+b", "· | 3+c"]);
  });

  test("two hunks stay two headers (3)", () => {
    const d = parseUnified("@@ -1 +1 @@\n-a\n+b\n@@ -9 +9 @@\n-x\n+y\n");
    expect(show(splitDiff(d).rows)).toEqual(["@@ -1 +1 @@", "1-a | 1+b", "@@ -9 +9 @@", "9-x | 9+y"]);
  });

  test("a huge diff is cut at DIFF_MAX_LINES rows and says so (4)", () => {
    const n = DIFF_MAX_LINES * 2;
    const body = Array.from({ length: n }, (_, i) => `+l${i}`).join("\n");
    const got = splitDiff(parseUnified(`@@ -0,0 +1,${n} @@\n${body}\n`));
    expect(got.rows.length).toBe(DIFF_MAX_LINES);
    expect(got.capped).toBe(true);
    const small = splitDiff(parseUnified("@@ -1 +1 @@\n-a\n+b\n"));
    expect(small.capped).toBe(false);
  });
});

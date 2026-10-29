/*
 * workspace Task 6: the transcript's pure pieces (spec 2026-10-28-workspace-ui
 * §3, §4): pages and live frames merged by seq, tool calls paired with their
 * results, the collapsed line of a tool card, the size note of a cut body,
 * and find over the data.
 *
 * Ways it can fail, written before the code:
 * 1. a frame already on a page (a reconnect replays it) shows twice, or an
 *    older page repeats rows the latest page has;
 * 2. a frame past a gap (seq jumps) is taken as if nothing was missed, so a
 *    message is lost without a refetch; the refetch then drops rows the
 *    stream had added;
 * 3. entries out of seq order (an older page after frames);
 * 4. a tool result paired with another call, a result whose call is on an
 *    older page lost, or a call without a result hidden;
 * 5. a tool line that is empty, multi-line, unbounded, or reads a body that
 *    is not JSON as a crash;
 * 6. a body cut at the redaction or transcript limit, or served as a
 *    preview, without saying so (and how big it was);
 * 7. find that searches only what is on screen, matches markup or patterns
 *    instead of plain text, or misses a tool's input.
 */
import { describe, expect, test } from "vitest";
import type { TranscriptEntry, TranscriptPage } from "../api/types";
import {
  addFrame,
  addOlder,
  findItems,
  fromPage,
  mergeLatest,
  sizeNote,
  toItems,
  toolLine,
} from "./transcript";

const e = (seq: number, over: Partial<TranscriptEntry> = {}): TranscriptEntry => ({
  seq,
  at: "2026-10-29T10:00:00+00:00",
  kind: "assistant",
  source: null,
  tool: null,
  tool_id: null,
  is_error: null,
  body: `message ${seq}`,
  body_bytes: 9,
  preview: false,
  body_url: null,
  ...over,
});
const page = (entries: TranscriptEntry[], next_before: number | null = null, legacy = false): TranscriptPage => ({
  entries,
  next_before,
  legacy,
});
const seqs = (log: { entries: TranscriptEntry[] }) => log.entries.map((x) => x.seq);

describe("merging pages and frames (1, 2, 3)", () => {
  test("a page, then frames in order", () => {
    let log = fromPage(page([e(3), e(4)], 3));
    expect(log).toMatchObject({ olderBefore: 3, last: 4, stale: false, legacy: false });
    log = addFrame(log, e(5));
    expect(seqs(log)).toEqual([3, 4, 5]);
    expect(log.last).toBe(5);
  });
  test("a replayed frame changes nothing", () => {
    const log = fromPage(page([e(1), e(2)]));
    expect(addFrame(log, e(2))).toBe(log);
    expect(addFrame(log, e(1))).toBe(log);
  });
  test("a frame past a gap is kept and marks the log stale", () => {
    const log = addFrame(fromPage(page([e(1), e(2)])), e(5));
    expect(log.stale).toBe(true);
    expect(seqs(log)).toEqual([1, 2, 5]);
  });
  test("the refetch fills the gap and keeps what the stream added", () => {
    const stale = addFrame(addFrame(fromPage(page([e(1), e(2)])), e(5)), e(6));
    const log = mergeLatest(stale, page([e(3), e(4), e(5)], null));
    expect(seqs(log)).toEqual([1, 2, 3, 4, 5, 6]);
    expect(log).toMatchObject({ stale: false, last: 6 });
  });
  test("an older page goes first, without repeats", () => {
    const log = addOlder(fromPage(page([e(5), e(6)], 5)), page([e(3), e(4), e(5)], 3));
    expect(seqs(log)).toEqual([3, 4, 5, 6]);
    expect(log.olderBefore).toBe(3);
    expect(addOlder(log, page([e(1), e(2)], null)).olderBefore).toBeNull();
  });
  test("an empty first page: the first frame is not a gap", () => {
    const log = addFrame(fromPage(page([])), e(1));
    expect(log).toMatchObject({ stale: false, last: 1 });
  });
  test("a legacy page says so", () => {
    expect(fromPage(page([e(10)], null, true)).legacy).toBe(true);
  });
});

describe("toItems (4)", () => {
  const use = (seq: number, id: string | null, tool = "Read") =>
    e(seq, { kind: "tool_use", tool, tool_id: id, body: JSON.stringify({ file_path: "src/a.py" }) });
  const result = (seq: number, id: string, error = false) =>
    e(seq, { kind: "tool_result", tool: "Read", tool_id: id, is_error: error, body: "ok" });

  test("a call and its result are one card; text stays its own row", () => {
    const items = toItems([e(1), use(2, "a"), use(3, "b"), result(4, "b"), result(5, "a", true), e(6)]);
    expect(items.map((i) => i.kind)).toEqual(["text", "tool", "tool", "text"]);
    const [, a, b] = items;
    expect(a).toMatchObject({ kind: "tool", use: { seq: 2 }, result: { seq: 5, is_error: true } });
    expect(b).toMatchObject({ kind: "tool", use: { seq: 3 }, result: { seq: 4 } });
  });
  test("a call still open, a call with no id, and a result whose call is not loaded", () => {
    const items = toItems([result(1, "gone"), use(2, null), use(3, "open")]);
    expect(items).toMatchObject([
      { kind: "tool", use: null, result: { seq: 1 } },
      { kind: "tool", use: { seq: 2 }, result: null },
      { kind: "tool", use: { seq: 3 }, result: null },
    ]);
    expect(new Set(items.map((i) => i.key)).size).toBe(3);
  });
});

describe("toolLine (5)", () => {
  test.each([
    ["Read", { file_path: "src/web/api.py" }, "Read src/web/api.py"],
    ["Edit", { file_path: "src/a.py", old_string: "x", new_string: "y" }, "Edit src/a.py"],
    ["Write", { file_path: "plans/x.md", content: "hi" }, "Write plans/x.md"],
    ["Bash", { command: "pytest -q\necho done" }, "Run pytest -q"],
    ["Grep", { pattern: "TODO" }, 'Search for "TODO"'],
    ["Glob", { pattern: "**/*.ts" }, "Find **/*.ts"],
    ["WebSearch", { query: "sqlite wal" }, 'Search the web for "sqlite wal"'],
    ["TodoWrite", { todos: [] }, "Update the plan"],
    ["mcp__switchboard__ask", { q: 1 }, "switchboard: ask"],
    ["Mystery", { a: 1 }, "Mystery"],
  ])("%s", (tool, input, line) => {
    expect(toolLine(tool, JSON.stringify(input))).toBe(line);
  });
  test("one bounded line, whatever the body", () => {
    const line = toolLine("Bash", JSON.stringify({ command: "x".repeat(5000) }));
    expect(line.length).toBeLessThanOrEqual(121);
    expect(line.endsWith("…")).toBe(true);
    expect(toolLine("Read", "not json {")).toBe("Read");
    expect(toolLine(null, "")).toBe("Tool");
  });
});

describe("sizeNote (6)", () => {
  test("cut at the redaction limit", () => {
    const body = "out\n[switchboard: 1813504 bytes past the 256 KB redaction limit were not kept]";
    expect(sizeNote(e(1, { kind: "tool_result", body, body_bytes: 2_097_152 }))).toBe(
      "The output was 2.1 MB; the first 256 KB was kept.",
    );
  });
  test("cut at the transcript limit, an input", () => {
    const body = "x\n[switchboard: 50 bytes past the 1 MB transcript limit were not kept]";
    expect(sizeNote(e(1, { kind: "tool_use", body, body_bytes: 14_200_000 }))).toBe(
      "The input was 14.2 MB; the first 1 MB was kept.",
    );
  });
  test("a preview of a body kept whole", () => {
    expect(sizeNote(e(1, { kind: "tool_result", preview: true, body_bytes: 40_000 }))).toBe(
      "Showing the first 16 KB of 40 KB.",
    );
  });
  test("nothing to say", () => {
    expect(sizeNote(e(1))).toBeNull();
    expect(sizeNote(e(1, { body: "say [switchboard: 5 bytes past the 256 KB redaction limit were not kept] in text" }))).toBeNull();
  });
});

describe("findItems (7)", () => {
  const items = toItems([
    e(1, { body: "Planning **the** Login page" }),
    e(2, { kind: "tool_use", tool: "Bash", tool_id: "t", body: JSON.stringify({ command: "grep -n login src" }) }),
    e(3, { kind: "tool_result", tool_id: "t", body: "src/a.py:1: login()" }),
    e(4, { body: "a.b*c" }),
  ]);
  test("plain, case-insensitive, over every item; tool input and output count", () => {
    expect(findItems(items, "LOGIN")).toEqual([0, 1]);
    expect(findItems(items, "a.b*")).toEqual([2]);
    expect(findItems(items, ".*")).toEqual([]);
    expect(findItems(items, "  ")).toEqual([]);
  });
});

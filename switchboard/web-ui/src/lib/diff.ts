// workspace Task 6 (spec 2026-10-28-workspace-ui §4): the diffs of a tool
// card. An Edit's old and new strings as a line diff (Myers, bounded), a
// MultiEdit as one diff per edit, a Write as all added, and a Codex file
// change's own unified diffs (from its result). Bounded: a side past
// DIFF_MAX_LINES is cut with `capped`, and a diff past MAX_D edits shows the
// changed middle as removed then added, so no input can freeze the page.
import { parseBody } from "./transcript";

export interface DiffLine {
  /** " " same, "-" removed, "+" added, "@" a hunk header. */
  op: " " | "-" | "+" | "@";
  text: string;
  old: number | null;
  new: number | null;
}

export interface Diff {
  lines: DiffLine[];
  added: number;
  removed: number;
  capped: boolean;
}

export const DIFF_MAX_LINES = 4000;
const MAX_D = 1000;

function linesOf(text: string): string[] {
  if (text === "") return [];
  const lines = text.split(/\r?\n/);
  if (lines.at(-1) === "") lines.pop();
  return lines;
}

function count(lines: DiffLine[], capped: boolean): Diff {
  let added = 0;
  let removed = 0;
  for (const l of lines) {
    if (l.op === "+") added += 1;
    else if (l.op === "-") removed += 1;
  }
  return { lines, added, removed, capped };
}

/** The shortest edit script of a and b as "same / removed / added" ops, or
 * null past MAX_D edits. */
function myers(a: string[], b: string[]): (" " | "-" | "+")[] | null {
  const n = a.length;
  const m = b.length;
  const max = Math.min(n + m, MAX_D);
  const off = max + 1;
  let v = new Int32Array(2 * max + 3);
  const trace: Int32Array[] = [];
  for (let d = 0; d <= max; d++) {
    trace.push(v.slice());
    const next = v.slice();
    for (let k = -d; k <= d; k += 2) {
      let x = k === -d || (k !== d && v[off + k - 1]! < v[off + k + 1]!) ? v[off + k + 1]! : v[off + k - 1]! + 1;
      let y = x - k;
      while (x < n && y < m && a[x] === b[y]) {
        x += 1;
        y += 1;
      }
      next[off + k] = x;
      if (x >= n && y >= m) {
        trace.push(next);
        return backtrack(trace, a.length, b.length, off);
      }
    }
    v = next;
  }
  return null;
}

function backtrack(trace: Int32Array[], n: number, m: number, off: number): (" " | "-" | "+")[] {
  const ops: (" " | "-" | "+")[] = [];
  let x = n;
  let y = m;
  for (let d = trace.length - 2; d >= 0; d--) {
    const v = trace[d]!;
    const k = x - y;
    const down = k === -d || (k !== d && v[off + k - 1]! < v[off + k + 1]!);
    const prevK = down ? k + 1 : k - 1;
    const prevX = d === 0 ? 0 : v[off + prevK]!;
    const prevY = d === 0 ? 0 : prevX - prevK;
    while (x > prevX && y > prevY) {
      ops.push(" ");
      x -= 1;
      y -= 1;
    }
    if (d > 0) ops.push(down ? "+" : "-");
    x = prevX;
    y = prevY;
  }
  return ops.reverse();
}

/** A line diff of `before` and `after` (CRLF reads as LF). */
export function lineDiff(before: string, after: string): Diff {
  let a = linesOf(before);
  let b = linesOf(after);
  const capped = a.length + b.length > DIFF_MAX_LINES;
  if (capped) {
    a = a.slice(0, DIFF_MAX_LINES / 2);
    b = b.slice(0, DIFF_MAX_LINES / 2);
  }
  // the common ends first: a small edit in a big file is a small search
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head += 1;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail += 1;
  const midA = a.slice(head, a.length - tail);
  const midB = b.slice(head, b.length - tail);
  const ops = capped ? null : myers(midA, midB);
  const lines: DiffLine[] = [];
  let i = 0;
  let j = 0;
  const same = () => {
    lines.push({ op: " ", text: a[i]!, old: i + 1, new: j + 1 });
    i += 1;
    j += 1;
  };
  for (let h = 0; h < head; h++) same();
  if (ops) {
    for (const op of ops) {
      if (op === " ") same();
      else if (op === "-") lines.push({ op, text: a[i]!, old: ++i, new: null });
      else lines.push({ op, text: b[j]!, old: null, new: ++j });
    }
  } else {
    for (const text of midA) lines.push({ op: "-", text, old: ++i, new: null });
    for (const text of midB) lines.push({ op: "+", text, old: null, new: ++j });
  }
  for (let t = 0; t < tail; t++) same();
  return count(lines, capped);
}

const HUNK = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/;

/** A unified diff (Codex's file changes, a worktree's git diff): its hunks,
 * numbered. 053: only a hunk's own lines are lines of the file, counted off
 * its header; git's file headers around them (`diff --git`, `index`, `new
 * file mode`, `---`/`+++`) are not, before the first hunk or between files. */
export function parseUnified(diff: string): Diff {
  let src = linesOf(diff);
  const capped = src.length > DIFF_MAX_LINES;
  if (capped) src = src.slice(0, DIFF_MAX_LINES);
  const lines: DiffLine[] = [];
  let old = 0;
  let neu = 0;
  let oldLeft = 0; // lines of the hunk still to come, by side
  let newLeft = 0;
  for (const text of src) {
    const hunk = HUNK.exec(text);
    if (hunk) {
      old = Number(hunk[1]);
      neu = Number(hunk[3]);
      oldLeft = hunk[2] === undefined ? 1 : Number(hunk[2]);
      newLeft = hunk[4] === undefined ? 1 : Number(hunk[4]);
      lines.push({ op: "@", text, old: null, new: null });
    } else if (text.startsWith("\\")) continue; // "\ No newline at end of file"
    else if (oldLeft <= 0 && newLeft <= 0) continue; // a file header, not a line
    else if (text.startsWith("+")) {
      lines.push({ op: "+", text: text.slice(1), old: null, new: neu++ });
      newLeft -= 1;
    } else if (text.startsWith("-")) {
      lines.push({ op: "-", text: text.slice(1), old: old++, new: null });
      oldLeft -= 1;
    } else {
      lines.push({ op: " ", text: text.slice(1), old: old++, new: neu++ });
      oldLeft -= 1;
      newLeft -= 1;
    }
  }
  return count(lines, capped);
}

export interface FileEdit {
  path: string;
  diff: Diff;
}

const record = (v: unknown): Record<string, unknown> =>
  v !== null && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : {};
const text = (v: unknown): string => (typeof v === "string" ? v : "");

/** The file edits a tool call made, each with its diff; [] for a tool that
 * is not an edit, or a body that is not JSON. */
export function editsOf(tool: string | null, input: string, result: string | null): FileEdit[] {
  if (tool !== "Edit" && tool !== "MultiEdit" && tool !== "Write") return [];
  const body = record(parseBody(input));
  const path = text(body.file_path);
  // Codex: a file change carries its unified diffs in its result
  const changes = record(result === null ? null : parseBody(result)).changes;
  if (Array.isArray(changes) && changes.length > 0)
    return changes.map((c) => ({ path: text(record(c).path), diff: parseUnified(text(record(c).diff)) }));
  if (!path) return [];
  if (tool === "Write") return [{ path, diff: lineDiff("", text(body.content)) }];
  if (tool === "MultiEdit" && Array.isArray(body.edits))
    return body.edits.map((e) => ({ path, diff: lineDiff(text(record(e).old_string), text(record(e).new_string)) }));
  if (tool === "Edit" && ("old_string" in body || "new_string" in body))
    return [{ path, diff: lineDiff(text(body.old_string), text(body.new_string)) }];
  return [];
}

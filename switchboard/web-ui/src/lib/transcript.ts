// workspace Task 6 (spec 2026-10-28-workspace-ui §3, §4): a run's transcript
// as the session view holds it. Pages (GET /runs/{id}/transcript) and live
// frames (its SSE stream, `id: <seq>`) merge by seq: a replayed frame is a
// no-op, a frame past a gap marks the log stale (the view refetches the
// latest page and merges it). Tool calls pair with their results by tool id.
// Every text here is plain: find matches text, never a pattern or markup.
import type { TranscriptEntry, TranscriptPage } from "../api/types";

export interface Log {
  entries: TranscriptEntry[]; // by seq
  /** `before` for the next older page; null when none is left. */
  olderBefore: number | null;
  legacy: boolean;
  /** The newest seq held (0: none). */
  last: number;
  /** A frame came past a gap: refetch the latest page. */
  stale: boolean;
}

const lastOf = (entries: TranscriptEntry[]) => entries.at(-1)?.seq ?? 0;

function union(a: TranscriptEntry[], b: TranscriptEntry[]): TranscriptEntry[] {
  const bySeq = new Map<number, TranscriptEntry>();
  for (const x of a) bySeq.set(x.seq, x);
  for (const x of b) bySeq.set(x.seq, x);
  return [...bySeq.values()].sort((x, y) => x.seq - y.seq);
}

export function fromPage(page: TranscriptPage): Log {
  const entries = union([], page.entries);
  return { entries, olderBefore: page.next_before, legacy: page.legacy, last: lastOf(entries), stale: false };
}

/** An older page, put first. */
export function addOlder(log: Log, page: TranscriptPage): Log {
  const entries = union(page.entries, log.entries);
  return { ...log, entries, olderBefore: page.next_before, last: lastOf(entries) };
}

/** The latest page again (after a gap or a reset): fills what was missed and
 * keeps everything held, older pages and newer frames alike. */
export function mergeLatest(log: Log, page: TranscriptPage): Log {
  const entries = union(log.entries, page.entries);
  return { ...log, entries, legacy: page.legacy, last: lastOf(entries), stale: false };
}

/** One live frame. The same object back when it is already held. */
export function addFrame(log: Log, entry: TranscriptEntry): Log {
  if (entry.seq <= log.last && log.entries.some((x) => x.seq === entry.seq)) return log;
  const gap = entry.seq > log.last + 1;
  const entries = entry.seq > log.last ? [...log.entries, entry] : union(log.entries, [entry]);
  return { ...log, entries, last: lastOf(entries), stale: log.stale || gap };
}

export type Item =
  | { key: string; kind: "text"; entry: TranscriptEntry }
  | { key: string; kind: "tool"; use: TranscriptEntry | null; result: TranscriptEntry | null };

/** The rows of the view: a tool call and its result are one card (at the
 * call's place); a result whose call is not loaded is a card of its own. */
export function toItems(entries: TranscriptEntry[]): Item[] {
  const items: Item[] = [];
  const open = new Map<string, Extract<Item, { kind: "tool" }>>();
  for (const entry of entries) {
    if (entry.kind === "tool_use") {
      const item = { key: `t${entry.seq}`, kind: "tool" as const, use: entry, result: null };
      if (entry.tool_id) open.set(entry.tool_id, item);
      items.push(item);
    } else if (entry.kind === "tool_result") {
      const call = entry.tool_id ? open.get(entry.tool_id) : undefined;
      if (call && call.result === null) {
        call.result = entry;
        open.delete(entry.tool_id!);
      } else items.push({ key: `r${entry.seq}`, kind: "tool", use: null, result: entry });
    } else items.push({ key: `m${entry.seq}`, kind: "text", entry });
  }
  return items;
}

/** A tool body as JSON, or null when it is not. */
export function parseBody(body: string): unknown {
  try {
    return JSON.parse(body) as unknown;
  } catch {
    return null;
  }
}

const LINE_MAX = 120;

function bound(text: string): string {
  const line = text.split("\n", 1)[0]!.trim();
  return line.length > LINE_MAX ? `${line.slice(0, LINE_MAX)}…` : line;
}

/** The collapsed card's one line: "Read src/a.py", "Run pytest -q". */
export function toolLine(tool: string | null, body: string): string {
  const name = tool ?? "Tool";
  const parsed = parseBody(body);
  const input = parsed !== null && typeof parsed === "object" ? (parsed as Record<string, unknown>) : {};
  const str = (key: string) => (typeof input[key] === "string" ? (input[key] as string) : "");
  const path = str("file_path") || str("notebook_path") || str("path");
  if (name.startsWith("mcp__")) {
    const [, server, ...rest] = name.split("__");
    return bound(`${server}: ${rest.join("__")}`);
  }
  switch (name) {
    case "Read":
    case "Edit":
    case "MultiEdit":
    case "Write":
    case "NotebookEdit":
      return bound(path ? `${name} ${path}` : name);
    case "Bash": {
      const cmd = Array.isArray(input.command) ? input.command.join(" ") : str("command");
      return bound(cmd ? `Run ${cmd}` : "Run a command");
    }
    case "Grep":
      return bound(str("pattern") ? `Search for "${str("pattern")}"` : "Search");
    case "Glob":
      return bound(str("pattern") ? `Find ${str("pattern")}` : "Find files");
    case "WebFetch":
      return bound(str("url") ? `Fetch ${str("url")}` : "Fetch a page");
    case "WebSearch":
      return bound(str("query") ? `Search the web for "${str("query")}"` : "Search the web");
    case "TodoWrite":
      return "Update the plan";
    case "Task":
    case "Agent":
      return bound(str("description") ? `Start a helper: ${str("description")}` : "Start a helper");
    default:
      return bound(name);
  }
}

/** "14.2 MB", "40 KB" (powers of 1000, as the Worktrees page counts). */
export function sizeText(bytes: number): string {
  const units = ["B", "KB", "MB", "GB"];
  let n = bytes;
  let i = 0;
  while (n >= 1000 && i < units.length - 1) {
    n /= 1000;
    i += 1;
  }
  return `${i === 0 || n >= 100 ? Math.round(n) : Number(n.toFixed(1))} ${units[i]}`;
}

const CUT = /\n\[switchboard: \d+ bytes past the (256 KB redaction|1 MB transcript) limit were not kept\]$/;

/** What a card says about a body that is not all here: cut when stored (the
 * marker ends it), or served as a preview. Null when it is whole. */
export function sizeNote(entry: TranscriptEntry): string | null {
  const cut = CUT.exec(entry.body);
  if (cut && entry.kind !== "assistant" && entry.kind !== "user") {
    const what = entry.kind === "tool_use" ? "input" : "output";
    const kept = cut[1]!.startsWith("256") ? "256 KB" : "1 MB";
    return `The ${what} was ${sizeText(entry.body_bytes)}; the first ${kept} was kept.`;
  }
  if (entry.preview) return `Showing the first 16 KB of ${sizeText(entry.body_bytes)}.`;
  return null;
}

/** The text an item is found by: a message's text, a tool's input and
 * output. */
export function itemText(item: Item): string {
  if (item.kind === "text") return item.entry.body;
  return `${item.use?.tool ?? item.result?.tool ?? ""}\n${item.use?.body ?? ""}\n${item.result?.body ?? ""}`;
}

/** The indexes of the items holding `query` (plain, case-insensitive). */
export function findItems(items: Item[], query: string): number[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return [];
  const hits: number[] = [];
  items.forEach((item, i) => {
    if (itemText(item).toLowerCase().includes(needle)) hits.push(i);
  });
  return hits;
}

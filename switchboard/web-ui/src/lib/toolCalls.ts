// 083 T6: a tool call's row facts, read from the run's own events (no new API).
// A `run.tool` event carries {tool, summary, tool_id?} (switchboard/activity.py:
// the summary is already bounded and secret-free). Its duration runs to the
// `run.runtime.tool_result` with the same tool_id; a call with a tool_id is
// closed by its result only (an unrelated event after it does not end it). A
// call without one (an older server) runs to the next event. Otherwise open.
import type { ApiEvent } from "../api/types";

const PATH_TOOLS = new Set(["Read", "Write", "Edit", "MultiEdit", "NotebookEdit"]);
export const TOOL_RESULT = "run.runtime.tool_result";

type Data = Record<string, unknown>;
const dataOf = (e: ApiEvent): Data => (e.data ?? {}) as Data;

/** The tool's name, or "" when the event names none. */
export function toolName(e: ApiEvent): string {
  const t = dataOf(e).tool;
  return typeof t === "string" ? t : "";
}

/** What the call worked on: a path tool's file name (never the full path,
 * COPY rule 5), a command, a pattern or a URL. "" when there is none. */
export function toolTarget(e: ApiEvent): string {
  const d = dataOf(e);
  const s = typeof d.summary === "string" ? d.summary.trim() : "";
  if (!s || typeof d.tool !== "string") return "";
  if (PATH_TOOLS.has(d.tool)) return s.replace(/\/+$/, "").split("/").pop() ?? s;
  return s;
}

export interface Span {
  /** milliseconds, or null while open */
  ms: number | null;
  open: boolean;
}

/** Each run.tool event's span, keyed by event id. Two linear passes, no inner scan. */
export function toolSpans(events: ApiEvent[]): Map<number, Span> {
  const results = new Map<string, number>();
  for (const e of events) {
    const id = dataOf(e).tool_id;
    if (e.kind === TOOL_RESULT && typeof id === "string" && !results.has(id)) results.set(id, Date.parse(e.at));
  }
  const spans = new Map<number, Span>();
  for (let i = 0; i < events.length; i++) {
    const e = events[i]!;
    if (e.kind !== "run.tool") continue;
    const start = Date.parse(e.at);
    const id = dataOf(e).tool_id;
    // with a tool_id only its result closes it; without one, the next event does
    const next = events[i + 1];
    const end = typeof id === "string" ? results.get(id) : next ? Date.parse(next.at) : undefined;
    if (end === undefined) spans.set(e.id, { ms: null, open: true });
    else if (Number.isNaN(start) || Number.isNaN(end)) spans.set(e.id, { ms: null, open: false });
    else spans.set(e.id, { ms: Math.max(0, end - start), open: false });
  }
  return spans;
}

/** "41s", "2m 5s", "1h 3m". */
export function duration(ms: number): string {
  const s = Math.floor(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

/** The newest tool call, or null. */
export function latestTool(events: ApiEvent[]): ApiEvent | null {
  for (let i = events.length - 1; i >= 0; i--) if (events[i]!.kind === "run.tool") return events[i]!;
  return null;
}

/** The words of a call in a mono line: a command alone, else tool and target. */
export function callText(e: ApiEvent): string {
  const tool = toolName(e);
  const target = toolTarget(e);
  if (tool === "Bash" && target) return target;
  return [tool, target].filter(Boolean).join(" ");
}

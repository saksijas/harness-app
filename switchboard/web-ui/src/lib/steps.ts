import type { ApiEvent } from "../api/types";

// repolish Task 10: the browser only groups; the words come from the server's step.
// P2e Task 8: edit and run lead a summary; the rest follow in this order.
const ORDER = ["edit", "run", "read", "search", "web", "tool"] as const;
const NAMED = 2; // categories a summary names; the rest become "+N more"
const PHRASE: Record<string, [string, string, string]> = {
  read: ["Read", "file", "files"],
  search: ["searched", "time", "times"],
  edit: ["edited", "file", "files"],
  run: ["ran", "command", "commands"],
  web: ["visited", "page", "pages"],
  tool: ["used", "tool", "tools"],
};

export type Entry =
  | { type: "single"; event: ApiEvent }
  | { type: "group"; events: ApiEvent[]; counts: [string, number][]; summary: string; failed: number };

function rank(g: string): number {
  const i = (ORDER as readonly string[]).indexOf(g);
  return i < 0 ? ORDER.length : i;
}

/** The tool ids a `run.runtime.tool_result` event reported failed. A result
 * arrives after its row (and a live row is not rewritten), so the list is read
 * as a whole; the server also copies `is_error` onto the row of a served page. */
export function failedToolIds(events: ApiEvent[]): Set<string> {
  const ids = new Set<string>();
  for (const e of events) {
    const d = (e.data ?? {}) as Record<string, unknown>;
    if (e.kind === "run.runtime.tool_result" && d.is_error === true && typeof d.tool_id === "string") ids.add(d.tool_id);
  }
  return ids;
}

/** A step the runtime reported as failed (`is_error`, `ok: false` or `failed: true`, or a failed result for its `tool_id`). */
export function stepFailed(e: ApiEvent, failedIds?: Set<string>): boolean {
  const d = (e.data ?? {}) as Record<string, unknown>;
  if (typeof d.tool_id === "string" && failedIds?.has(d.tool_id)) return true;
  return d.is_error === true || d.ok === false || d.failed === true;
}

// P2e Task 8: at most two categories, then "+N more" counting the steps left out.
function summary(counts: [string, number][]): string {
  const rest = counts.slice(NAMED).reduce((sum, [, n]) => sum + n, 0);
  const named = counts
    .slice(0, NAMED)
    .map(([g, n], i) => {
      const [verb, one, many] = PHRASE[g] ?? PHRASE.tool!;
      const v = i === 0 ? verb.charAt(0).toUpperCase() + verb.slice(1) : verb.toLowerCase();
      return `${v} ${n} ${n === 1 ? one : many}`;
    })
    .join(" · ");
  return rest > 0 ? `${named} · +${rest} more` : named;
}

// 083 T6: `groups` limits which step groups merge (the transcript groups reads only)
export function groupSteps(events: ApiEvent[], opts: { live: boolean; groups?: string[] }): { entries: Entry[]; hidden: number } {
  const entries: Entry[] = [];
  const failedIds = failedToolIds(events);
  let hidden = 0;
  let run: ApiEvent[] = [];
  const flush = () => {
    if (run.length === 1) entries.push({ type: "single", event: run[0]! });
    if (run.length > 1) {
      const tally = new Map<string, number>();
      // a failure is never counted as a success of its category
      let failed = 0;
      for (const e of run) {
        if (stepFailed(e, failedIds)) failed += 1;
        else tally.set(e.step!.group!, (tally.get(e.step!.group!) ?? 0) + 1);
      }
      const counts = [...tally].sort((a, b) => rank(a[0]) - rank(b[0]));
      entries.push({ type: "group", events: run, counts, summary: summary(counts), failed });
    }
    run = [];
  };
  const visible = events.filter((e) => {
    if (e.step?.kind === "hidden") {
      // a tool result only marks its row failed; it is not a routine event the reader missed
      if (e.kind !== "run.runtime.tool_result") hidden += 1;
      return false;
    }
    return true;
  });
  visible.forEach((e, i) => {
    const last = opts.live && i === visible.length - 1;
    const joins = !!e.step?.group && (!opts.groups || opts.groups.includes(e.step.group)); // 083 T6
    if (e.step?.kind === "tool" && joins && !last) run.push(e);
    else {
      flush();
      entries.push({ type: "single", event: e });
    }
  });
  flush();
  return { entries, hidden };
}
// end repolish Task 10

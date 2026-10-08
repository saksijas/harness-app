import type { ApiEvent } from "../api/types";

// repolish Task 10: the browser only groups; the words come from the server's step.
const ORDER = ["read", "search", "edit", "run", "web", "tool"] as const;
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
  | { type: "group"; events: ApiEvent[]; counts: [string, number][]; summary: string };

function rank(g: string): number {
  const i = (ORDER as readonly string[]).indexOf(g);
  return i < 0 ? ORDER.length : i;
}

function summary(counts: [string, number][]): string {
  return counts
    .map(([g, n], i) => {
      const [verb, one, many] = PHRASE[g] ?? PHRASE.tool!;
      const v = i === 0 ? verb.charAt(0).toUpperCase() + verb.slice(1) : verb.toLowerCase();
      return `${v} ${n} ${n === 1 ? one : many}`;
    })
    .join(" · ");
}

export function groupSteps(events: ApiEvent[], opts: { live: boolean }): { entries: Entry[]; hidden: number } {
  const entries: Entry[] = [];
  let hidden = 0;
  let run: ApiEvent[] = [];
  const flush = () => {
    if (run.length === 1) entries.push({ type: "single", event: run[0]! });
    if (run.length > 1) {
      const tally = new Map<string, number>();
      for (const e of run) tally.set(e.step!.group!, (tally.get(e.step!.group!) ?? 0) + 1);
      const counts = [...tally].sort((a, b) => rank(a[0]) - rank(b[0]));
      entries.push({ type: "group", events: run, counts, summary: summary(counts) });
    }
    run = [];
  };
  const visible = events.filter((e) => {
    if (e.step?.kind === "hidden") {
      hidden += 1;
      return false;
    }
    return true;
  });
  visible.forEach((e, i) => {
    const last = opts.live && i === visible.length - 1;
    if (e.step?.kind === "tool" && e.step.group && !last) run.push(e);
    else {
      flush();
      entries.push({ type: "single", event: e });
    }
  });
  flush();
  return { entries, hidden };
}
// end repolish Task 10

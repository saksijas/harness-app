// workspace Task 5 (spec 2026-10-28-workspace-ui §2.2, §4, §5): the tree's
// pure pieces. One look per session state (the server's one state word,
// `workspace_api.session_state`, drawn the same way in the tree, the session
// header and the phone list), a worktree's dot, the filters, the rows the
// keyboard walks and the throttle on an agent message's refetch.
import type { TreeSession, TreeWorktree, WorkspaceTree } from "../api/types";
import type { Tone } from "./status";

export type SessionState = TreeSession["state"];
export type Glyph = "spin" | "dash" | "?" | "dot" | "!" | "ring";

/** Never colour alone: each state has its own glyph and a word. */
export const STATE_LOOK: Record<SessionState, { tone: Tone; glyph: Glyph; word: string }> = {
  running: { tone: "working", glyph: "spin", word: "Running" },
  quiet: { tone: "neutral", glyph: "dash", word: "Quiet" },
  waiting: { tone: "attention", glyph: "?", word: "Needs you" },
  idle: { tone: "neutral", glyph: "dot", word: "Idle" },
  failed: { tone: "danger", glyph: "!", word: "Failed" },
  ended: { tone: "neutral", glyph: "ring", word: "Ended" },
};

/** "Quiet 12 min" (Orca's honest "no recent update"); else the state's word. */
export function stateText(s: Pick<TreeSession, "state" | "quiet_minutes">): string {
  if (s.state === "quiet" && s.quiet_minutes !== null) return `Quiet ${s.quiet_minutes} min`;
  return STATE_LOOK[s.state].word;
}

export const PERMISSION_WORD: Record<TreeSession["permission_mode"], string> = {
  asks: "Asks you",
  skips: "Skips permissions",
  full_access: "Full access",
  sandboxed: "Sandboxed",
};

/** Most urgent first. */
const URGENCY: SessionState[] = ["waiting", "failed", "running", "quiet", "idle"];

/** A worktree's dot: its most urgent live session; null with none live. */
export function worktreeState(w: TreeWorktree): SessionState | null {
  const live = new Set(w.sessions.map((s) => s.state));
  return URGENCY.find((s) => live.has(s)) ?? null;
}

export type Filter = "all" | "needs" | "running";
export const FILTERS: { id: Filter; label: string }[] = [
  { id: "all", label: "All" },
  { id: "needs", label: "Needs you" },
  { id: "running", label: "Running" },
];

/** All: every row. Needs you: worktrees with a waiting session, that session
 * first. Running: worktrees with a running or quiet session. A repo with no
 * row left is dropped. */
export function filterTree(tree: WorkspaceTree, filter: Filter): WorkspaceTree {
  if (filter === "all") return tree;
  const keep =
    filter === "needs"
      ? (s: TreeSession) => s.state === "waiting"
      : (s: TreeSession) => s.state === "running" || s.state === "quiet";
  const repos = tree.repos
    .map((repo) => ({
      ...repo,
      worktrees: repo.worktrees
        .filter((w) => w.sessions.some(keep))
        .map((w) =>
          filter === "needs" ? { ...w, sessions: [...w.sessions.filter(keep), ...w.sessions.filter((s) => !keep(s))] } : w,
        ),
    }))
    .filter((repo) => repo.worktrees.length > 0);
  return { ...tree, repos };
}

export type RowKind = "repo" | "worktree" | "session" | "earlier";
export interface TreeRow {
  id: string;
  kind: RowKind;
  level: number;
  parent: string | null;
  expandable: boolean;
}

export const repoId = (alias: string) => `repo:${alias}`;
export const worktreeId = (key: string) => `wt:${key}`;
export const sessionId = (runId: string) => `s:${runId}`;
export const earlierId = (key: string) => `earlier:${key}`;

/** Repos open, and worktrees with a live session; "n earlier" closed. */
export function defaultOpen(tree: WorkspaceTree): Set<string> {
  const open = new Set<string>();
  for (const repo of tree.repos) {
    open.add(repoId(repo.alias));
    for (const w of repo.worktrees) if (w.sessions.length > 0) open.add(worktreeId(w.key));
  }
  return open;
}

/** The rows on screen, in order: what ↑ and ↓ walk. */
export function visibleRows(tree: WorkspaceTree, open: Set<string>): TreeRow[] {
  const rows: TreeRow[] = [];
  for (const repo of tree.repos) {
    const rid = repoId(repo.alias);
    rows.push({ id: rid, kind: "repo", level: 1, parent: null, expandable: true });
    if (!open.has(rid)) continue;
    for (const w of repo.worktrees) {
      const wid = worktreeId(w.key);
      const expandable = w.sessions.length > 0 || w.earlier.length > 0;
      rows.push({ id: wid, kind: "worktree", level: 2, parent: rid, expandable });
      if (!expandable || !open.has(wid)) continue;
      for (const s of w.sessions) rows.push({ id: sessionId(s.run_id), kind: "session", level: 3, parent: wid, expandable: false });
      if (w.earlier.length === 0) continue;
      const eid = earlierId(w.key);
      rows.push({ id: eid, kind: "earlier", level: 3, parent: wid, expandable: true });
      if (!open.has(eid)) continue;
      for (const s of w.earlier) rows.push({ id: sessionId(s.run_id), kind: "session", level: 4, parent: eid, expandable: false });
    }
  }
  return rows;
}

export interface Move {
  focus: string;
  /** Open or close this row. */
  toggle?: string;
  /** Open this session or worktree. */
  activate?: string;
}

/** What a key does on the focused row (the WAI-ARIA tree pattern); null for
 * a key the tree does not use. */
export function moveFocus(rows: TreeRow[], open: Set<string>, current: string, key: string): Move | null {
  const at = rows.findIndex((r) => r.id === current);
  if (at < 0) return rows[0] ? { focus: rows[0].id } : null;
  const row = rows[at]!;
  const isOpen = row.expandable && open.has(row.id);
  switch (key) {
    case "ArrowDown":
      return { focus: rows[Math.min(at + 1, rows.length - 1)]!.id };
    case "ArrowUp":
      return { focus: rows[Math.max(at - 1, 0)]!.id };
    case "Home":
      return { focus: rows[0]!.id };
    case "End":
      return { focus: rows[rows.length - 1]!.id };
    case "ArrowRight":
      if (!row.expandable) return { focus: row.id };
      if (!isOpen) return { focus: row.id, toggle: row.id };
      return { focus: rows[at + 1]?.parent === row.id ? rows[at + 1]!.id : row.id };
    case "ArrowLeft":
      if (isOpen) return { focus: row.id, toggle: row.id };
      return { focus: row.parent ?? row.id };
    case "Enter":
      if (row.kind === "session" || row.kind === "worktree") return { focus: row.id, activate: row.id };
      return { focus: row.id, toggle: row.id };
    default:
      return null;
  }
}

/** `fn` at once, then at most once per `ms`; the last call of a burst always
 * runs (at the end of its window). `cancel` drops a pending one. */
export function throttle(fn: () => void, ms: number): (() => void) & { cancel: () => void } {
  let last = -Infinity;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const run = () => {
    timer = undefined;
    last = Date.now();
    fn();
  };
  const call = () => {
    if (timer !== undefined) return;
    const wait = last + ms - Date.now();
    if (wait <= 0) run();
    else timer = setTimeout(run, wait);
  };
  call.cancel = () => {
    clearTimeout(timer);
    timer = undefined;
  };
  return call;
}

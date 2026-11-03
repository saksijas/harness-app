// 048 Task 5 (spec 2026-11-03-048-050 §3.6): the Agents list's pure pieces:
// the role chip text, the filters kept in the URL query, and the order (live
// first, then newest).

export type AgentStateWord = "running" | "quiet" | "waiting" | "idle" | "failed" | "ended";
type Row = { role: string; repo: string | null; state: AgentStateWord; started_at: string };

/** The filter chips' state groups. */
export type StateGroup = "live" | "needs" | "failed" | "ended";
export const STATE_GROUPS: { id: StateGroup; label: string }[] = [
  { id: "live", label: "Live" },
  { id: "needs", label: "Needs you" },
  { id: "failed", label: "Failed" },
  { id: "ended", label: "Ended" },
];

export type AgentFilters = { role: string | null; repo: string | null; state: StateGroup | null };

const ENDED = new Set<AgentStateWord>(["ended", "failed"]);
export const isLive = (state: AgentStateWord): boolean => !ENDED.has(state);

/** "agent · build" -> "agent"; a role without a detail is its own family. */
export const roleFamily = (role: string): string => role.split(" · ")[0]!;

const FAMILY_WORD: Record<string, string> = { judge: "PR judge" };

/** What the role chip says, and the family it filters by. */
export function roleChip(role: string): { text: string; family: string } {
  const family = roleFamily(role);
  const word = FAMILY_WORD[family] ?? family.charAt(0).toUpperCase() + family.slice(1);
  const rest = role.slice(family.length);
  return { text: word + rest, family };
}

function inGroup(state: AgentStateWord, group: StateGroup): boolean {
  if (group === "live") return isLive(state);
  if (group === "needs") return state === "waiting";
  return state === group;
}

export function matches(row: Row, f: AgentFilters): boolean {
  if (f.role && roleFamily(row.role) !== f.role) return false;
  if (f.repo && row.repo !== f.repo) return false;
  return !(f.state && !inGroup(row.state, f.state));
}

export function sortAgents<T extends Row>(rows: T[]): T[] {
  const newest = [...rows].sort((a, b) => (a.started_at < b.started_at ? 1 : a.started_at > b.started_at ? -1 : 0));
  return [...newest.filter((r) => isLive(r.state)), ...newest.filter((r) => !isLive(r.state))];
}

const GROUP_IDS = new Set<string>(STATE_GROUPS.map((g) => g.id));

export function filtersFrom(q: URLSearchParams): AgentFilters {
  const state = q.get("state");
  return {
    role: q.get("role") || null,
    repo: q.get("repo") || null,
    state: state && GROUP_IDS.has(state) ? (state as StateGroup) : null,
  };
}

/** The query string of `f` ("" with no filter), keys in a fixed order. */
export function searchOf(f: AgentFilters): string {
  const q = new URLSearchParams();
  if (f.role) q.set("role", f.role);
  if (f.repo) q.set("repo", f.repo);
  if (f.state) q.set("state", f.state);
  return q.toString();
}

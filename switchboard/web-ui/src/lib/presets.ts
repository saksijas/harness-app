// repolish Task 23: presets are grant shortcuts (spec §14, R13). A preset is
// never stored: it is read back from the repo's stored grants, so the picker
// shows what is really in force. yolo stays a repos.yaml setting.
import type { components } from "../api/schema";

type Grant = components["schemas"]["GrantOut"];
type GrantIn = components["schemas"]["GrantIn"];

export type Preset = "ask" | "edit" | "edit_run";
export const ROLES = ["planner", "builder", "reviewer", "stack_reviewer", "manual"];
export const PRESET_KINDS = {
  // "commands still ask": no bash kind at all (bash_read is a command kind).
  edit: ["read", "edit_in_worktree"],
  // bash covers read-only commands too (policy asks for ("bash_read", "bash")).
  edit_run: ["read", "edit_in_worktree", "bash"],
} as const satisfies Record<Exclude<Preset, "ask">, readonly string[]>;

// repolish final fix (C-m1): GET /api/grants lists only grants live on the
// daemon's clock; the browser clock never re-decides (it may be skewed).
const live = (x: Grant) => x.status === "active";
// end repolish final fix
const stored = (x: Grant) => x.source !== "config";
const same = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length && [...a].sort().join() === [...b].sort().join();

/** Stored grants in force that cover `repo` (its own, or every repo's). */
function covering(grants: Grant[], repo: string): Grant[] {
  return grants.filter((x) => stored(x) && live(x) && (x.repo === repo || x.repo === "*"));
}

export function presetOf(grants: Grant[], repo: string): Preset | "custom" {
  const inForce = covering(grants, repo); // repolish final fix (C-m1): no browser clock
  if (inForce.length === 0) return "ask";
  const [one] = inForce;
  if (inForce.length === 1 && one && one.repo === repo && same(one.roles, ROLES)) {
    for (const p of ["edit", "edit_run"] as const) if (same(one.kinds, PRESET_KINDS[p])) return p;
  }
  return "custom";
}

/** A repos.yaml `yolo: true` is a config grant on the repo (it cannot be revoked here). */
export function isYolo(grants: Grant[], repo: string): boolean {
  return grants.some((x) => x.source === "config" && x.repo === repo && x.status === "active");
}

// Pair Task 24: yolo is on by default and a repo inherits it. The config grant's
// reason says which: "repos.yaml yolo: true" or "switchboard.yaml yolo: true (inherited)".
export function yoloSource(grants: Grant[], repo: string): "repos.yaml" | "default" | null {
  const g = grants.find((x) => x.source === "config" && x.repo === repo && x.status === "active");
  if (!g) return null;
  return g.reason.includes("inherited") ? "default" : "repos.yaml";
}
// end Pair Task 24

/** What to delete (all of this repo's active stored grants, first) and what to create. */
export function planPreset(
  grants: Grant[],
  repo: string,
  target: Preset,
  expiresAt: string | null,
): { revoke: string[]; add: GrantIn | null } {
  const revoke = grants
    // Every active stored grant of the repo, whatever its expiry: a skewed
    // browser clock must not leave one in force under "Ask me first".
    .filter((x) => stored(x) && x.repo === repo && x.status === "active")
    .map((x) => x.id);
  if (target === "ask") return { revoke, add: null };
  return {
    revoke,
    add: { repo, roles: [...ROLES], kinds: [...PRESET_KINDS[target]], expires_at: expiresAt, reason: `preset: ${target}` },
  };
}

/** Whole minutes left; null when there is no expiry or it has passed (never negative). */
export function minutesLeft(expiresAt: string | null, now = Date.now()): number | null {
  if (!expiresAt) return null;
  const ms = Date.parse(expiresAt) - now;
  return ms > 0 ? Math.floor(ms / 60000) : null;
}

export type Duration = "hour" | "tonight" | "forever";
export function expiryFor(d: Duration, now = new Date()): string | null {
  if (d === "forever") return null;
  if (d === "hour") return new Date(now.getTime() + 3600_000).toISOString();
  const midnight = new Date(now);
  midnight.setHours(24, 0, 0, 0);
  return midnight.toISOString();
}
// end repolish Task 23

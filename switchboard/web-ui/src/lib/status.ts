// repolish Task 2: the one status vocabulary (spec §2). sb/status.py has the
// same words; status.test.ts checks both against rp_status.e2e.json.
import type { IconName } from "../components/icons";

export type Status =
  | "up_next" | "starting" | "working" | "waiting" | "needs_you"
  | "stuck" | "ready" | "done" | "quiet";

const LABELS: Record<Exclude<Status, "quiet">, string> = {
  up_next: "Up next",
  starting: "Starting…",
  working: "Working",
  waiting: "Waiting",
  needs_you: "Needs you",
  stuck: "Stuck",
  ready: "Ready to review",
  done: "Done",
};

/** A running run with no output for this long reads "quiet". (RunHeartbeatOut
 * has no freshness field; it has `minutes_since_output`.) */
export const QUIET_AFTER_MINUTES = 10;

export function statusLabel(s: Status, quietMinutes?: number): string {
  if (s === "quiet") return quietMinutes && quietMinutes >= 1 ? `Quiet for ${quietMinutes} min` : "Quiet for a while";
  return Object.hasOwn(LABELS, s) ? LABELS[s as keyof typeof LABELS] : "Waiting";
}

type RunLike = {
  status: string;
  pending_question_id?: string | null;
  heartbeat?: { minutes_since_output?: number | null } | null;
  minutes_since_output?: number | null; // repolish Task 16: /api/overview serves it flat
};

export function statusOf(run: RunLike): Status {
  if (run.pending_question_id) return "needs_you";
  switch (run.status) {
    case "starting": return "starting";
    case "running": {
      const quiet = run.heartbeat?.minutes_since_output ?? run.minutes_since_output; // repolish Task 16
      return typeof quiet === "number" && quiet >= QUIET_AFTER_MINUTES ? "quiet" : "working";
    }
    case "waiting": return "needs_you";
    case "failed": return "stuck";
    case "done":
    case "stopped": return "done";
    default: return "waiting";
  }
}

export function statusOfTask(task: { status: string }): Status {
  switch (task.status) {
    case "queued": return "up_next";
    case "active": return "working";
    case "delivered": return "ready";
    case "failed": return "stuck";
    case "done":
    case "cancelled": return "done";
    default: return "waiting";
  }
}

export function ringFor(s: Status): { tone: "working" | "attention" | "success" | "danger" | "neutral"; icon: IconName; motion: "spin" | "pulse" | "none" } {
  switch (s) {
    case "starting": return { tone: "working", icon: "dots", motion: "pulse" };
    case "working": return { tone: "working", icon: "spinner", motion: "spin" };
    case "needs_you": return { tone: "attention", icon: "hand", motion: "none" };
    case "quiet": return { tone: "attention", icon: "moon", motion: "none" };
    case "stuck": return { tone: "danger", icon: "alert", motion: "none" };
    case "ready": return { tone: "success", icon: "eye", motion: "none" };
    case "done": return { tone: "success", icon: "check", motion: "none" };
    case "up_next": return { tone: "neutral", icon: "clock", motion: "none" };
    default: return { tone: "neutral", icon: "pause", motion: "none" };
  }
}

// repolish Task 5
const ROLE_NAMES: Record<string, string> = { build: "Builder", plan: "Planner", review: "Reviewer" };

/** The word a person sees for a run's role; unknown roles are capitalized. */
export function roleName(role: string): string {
  if (Object.hasOwn(ROLE_NAMES, role)) return ROLE_NAMES[role]!;
  return role ? role.charAt(0).toUpperCase() + role.slice(1) : "Agent";
}
// end repolish Task 5

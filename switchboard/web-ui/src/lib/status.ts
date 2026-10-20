// repolish Task 2: the one status vocabulary (spec §2). sb/status.py has the
// same words; status.test.ts checks both against rp_status.e2e.json.
import type { IconName } from "../components/icons";
import type { NextAction, Stage } from "../api/types"; // P2e Task 3

export type Status =
  | "up_next" | "starting" | "working" | "waiting" | "needs_you"
  | "stuck" | "ready" | "done" | "quiet"
  | "failed" | "draft" | "cancelled"; // P2e Task 3: task-level words

const LABELS: Record<Exclude<Status, "quiet">, string> = {
  up_next: "Up next",
  starting: "Starting…",
  working: "Working",
  waiting: "Waiting",
  needs_you: "Needs you",
  stuck: "Stuck",
  ready: "Ready to review",
  done: "Done",
  failed: "Failed", // P2e Task 3
  draft: "Draft", // P2e Task 3
  cancelled: "Cancelled", // P2e Task 3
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

export type Tone = "working" | "attention" | "success" | "danger" | "neutral"; // P2e Task 3

export function ringFor(s: Status): { tone: Tone; icon: IconName; motion: "spin" | "pulse" | "none" } {
  switch (s) {
    // P2e Task 3
    case "failed": return { tone: "danger", icon: "x", motion: "none" };
    case "draft": return { tone: "neutral", icon: "edit", motion: "none" };
    case "cancelled": return { tone: "neutral", icon: "x", motion: "none" };
    // end P2e Task 3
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

// P2e Task 3: one task-level resolver (UI review U1), its roll-up and the
// status sentence (U4). The backend says where a task is and why
// (`TaskOut.stage.reason`, sb/web/task_stage.py); this file turns that into
// the one pill and the one sentence every page shows.

/** What a pill shows: ring + icon + word, never colour alone. */
export type Pill = { key: Status; word: string; tone: Tone; icon: IconName; pulse: boolean };

export function pillOf(s: Status, quietMinutes?: number): Pill {
  const ring = ringFor(s);
  return { key: s, word: statusLabel(s, quietMinutes), tone: ring.tone, icon: ring.icon, pulse: ring.motion !== "none" };
}

export type TaskLike = {
  status: string;
  mode?: string;
  stage?: Stage | null;
  next_action?: NextAction | null;
};

type Reason = Stage["reason"];

const REASON_STATUS: Record<Reason, Status> = {
  plan_gate: "needs_you", question: "needs_you", cap: "needs_you", budget: "needs_you",
  stalled: "stuck",
  error: "failed", checks_failing: "failed",
  planning: "working", building: "working", fixing_checks: "working", fixing_review: "working",
  checking: "working", reviewing: "working", publishing: "working", running: "working",
  capacity: "waiting", queued: "up_next", waiting: "waiting",
  waiting_config: "waiting", // Pair Task 18
  draft: "draft",
  watching: "ready", pr_open: "ready", idle: "ready", reviewed: "ready",
  merged: "done", done: "done", manual: "done",
  cancelled: "cancelled", closed: "cancelled",
};

/** A task without a stage (or with a reason this build does not know). */
function fromTaskStatus(status: string): Status {
  switch (status) {
    case "draft": return "draft";
    case "active": return "working";
    case "delivered": return "ready";
    case "failed": return "failed";
    case "done": return "done";
    case "cancelled": return "cancelled";
    case "queued": return "up_next";
    default: return "waiting";
  }
}

function reasonOf(task: TaskLike): Reason | null {
  const r = task.stage?.reason;
  return r && Object.hasOwn(REASON_STATUS, r) ? r : null;
}

/** Strict priority: needs you > stuck > failed > working > waiting (capacity,
 * then the queue's "Up next") > draft > ready (PR open) > done > cancelled. */
export function statusOfTask(task: TaskLike): Pill {
  const r = reasonOf(task);
  return pillOf(r ? REASON_STATUS[r] : fromTaskStatus(task.status));
}

const PRIORITY: Status[] = [
  "needs_you", "stuck", "failed", "quiet", "working", "starting",
  "waiting", "up_next", "draft", "ready", "done", "cancelled",
];

/** The worst of many (a task's runs, gate and watch; a list's tasks). */
export function rollUp<T extends { key: Status }>(statuses: T[]): T | null {
  const rank = (s: T) => {
    const i = PRIORITY.indexOf(s.key);
    return i === -1 ? PRIORITY.length : i;
  };
  return statuses.reduce<T | null>((worst, s) => (worst === null || rank(s) < rank(worst) ? s : worst), null);
}

const ROLE_OF_STAGE: Record<string, string> = { plan: "Planner", build: "Builder", review: "Reviewer" };
const VERB_OF_STAGE: Record<string, string> = {
  plan: "plan", build: "build", check: "run the checks", review: "review", pr: "open the pull request",
};
const NAME_OF_STAGE: Record<string, string> = { plan: "Plan", build: "Build", check: "Check", review: "Review", pr: "PR" };

/** "PR #412" from the PR link, else "The pull request". */
function prName(task: TaskLike): string {
  const m = /\/pull\/(\d+)/.exec(task.next_action?.href ?? "");
  return m ? `PR #${m[1]}` : "The pull request";
}

/** A stack stage key: `pr:11` -> "PR #11", `stack` -> "the whole stack". */
function stackPart(key: string | null | undefined): string {
  if (key?.startsWith("pr:")) return `PR #${key.slice(3)}`;
  return "the whole stack";
}

function roundText(stage: Stage): string {
  return stage.round && stage.round_cap ? ` (round ${stage.round} of ${stage.round_cap})` : "";
}

/** One plain sentence: what is happening, or what the task waits for. */
export function sentenceOfTask(task: TaskLike): string {
  const r = reasonOf(task);
  const stage = task.stage;
  if (!r || !stage) return `${pillOf(fromTaskStatus(task.status)).word}.`;
  const here = stage.kind === "manual" ? Object.keys(stage.states)[0] : stage.current;
  const role = (here && ROLE_OF_STAGE[here]) || "The agent";
  switch (r) {
    case "plan_gate": return "Waiting for you to approve the plan.";
    case "question": return "Waiting for you to answer a question.";
    case "cap": return "Out of fix rounds. Decide what to do next.";
    case "budget": return "The usage cap was reached. Decide what to do next.";
    case "stalled": return `${role} stopped making progress. Retry it or take over.`;
    case "error": return `Something went wrong at the ${(here && NAME_OF_STAGE[here]) || "current"} stage. Retry it.`;
    case "planning": return "Planner is writing the plan.";
    case "building": return "Builder is making the change.";
    case "fixing_checks": return `Builder is fixing failed checks${roundText(stage)}.`;
    case "fixing_review": return `Builder is fixing review notes${roundText(stage)}.`;
    case "checking": return "Running the checks.";
    case "reviewing":
      return stage.kind === "stack" ? `Reviewing ${stackPart(stage.current)}.` : "Reviewer is reviewing the change.";
    case "publishing": return "Opening the pull request.";
    case "running": return `${role} is working on it.`;
    case "capacity": return `Waiting for a free account to ${(here && VERB_OF_STAGE[here]) || "start"}.`;
    case "queued": return "Waiting in the queue.";
    case "waiting": return "Waiting to continue.";
    case "waiting_config": return "Waiting on a config fix."; // Pair Task 18
    case "draft": return "Not started yet.";
    case "idle": return `${role} finished its turn. Have a look.`;
    case "watching":
    case "pr_open": return `${prName(task)} is open and ready for review.`;
    case "checks_failing": return `${prName(task)} is open, but its checks are failing.`;
    case "merged": return `${prName(task)} was merged.`;
    case "closed": return `${prName(task)} was closed without merging.`;
    case "reviewed": return "The review is ready to read.";
    case "done": return "Done.";
    case "manual": return "Handed over to you to finish by hand.";
    case "cancelled": return "This task was cancelled.";
  }
}

/** A delivery step's state (WorkflowTimeline) as a pill. */
export function pillOfStep(state: string): Pill {
  switch (state) {
    case "running": return pillOf("working");
    case "waiting": return pillOf("needs_you");
    case "succeeded": return pillOf("done");
    case "failed": return pillOf("failed");
    case "cancelled":
    case "superseded": return pillOf("cancelled");
    default: return pillOf("waiting"); // pending, waiting_capacity
  }
}
// end P2e Task 3

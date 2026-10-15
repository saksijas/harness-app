// P2e Task 3: a task's pipeline (UI review §3.3): Plan, Build, Check, Review,
// PR for a delivery; the one stage of a manual task; PR 1 … PR n, then the
// whole stack, for a stack review. `compact` is dots only (lists); the full
// form names each stage. Every state is also in words for screen readers.
import type { Stage } from "../api/types";

const DELIVERY = ["plan", "build", "check", "review", "pr"];
const NAMES: Record<string, string> = { plan: "Plan", build: "Build", check: "Check", review: "Review", pr: "PR" };
const STATE_WORDS: Record<string, string> = {
  done: "done",
  current: "in progress",
  waiting: "not started",
  failed: "failed",
  skipped: "skipped",
};

function nameOf(key: string): string {
  if (key.startsWith("pr:")) return `PR #${key.slice(3)}`;
  if (key === "stack") return "Whole stack";
  return NAMES[key] ?? key;
}

/** The stage keys in pipeline order (a delivery's are fixed; the others keep
 * the server's order). */
function keysOf(stage: Stage): string[] {
  const keys = Object.keys(stage.states);
  if (stage.kind !== "delivery") return keys;
  return DELIVERY.filter((k) => keys.includes(k));
}

/** A short visible note: the build's round, or what a failed stage means. */
function noteOf(stage: Stage, key: string, state: string): string | null {
  if (state === "failed") return key === "review" ? "needs changes" : "failed";
  if (key === "build" && stage.kind === "delivery" && stage.round && stage.round_cap && state === "current") {
    return `round ${stage.round} of ${stage.round_cap}`;
  }
  return null;
}

export function StageStepper({ stage, compact = false }: { stage: Stage; compact?: boolean }) {
  return (
    <ol className={compact ? "stepper compact" : "stepper"} aria-label="Stages">
      {keysOf(stage).map((key) => {
        const state = stage.states[key] ?? "waiting";
        const note = compact ? null : noteOf(stage, key, state);
        return (
          <li
            key={key}
            className={`stepper-step step-${state}`}
            data-stage={key}
            data-state={state}
            aria-current={state === "current" ? "step" : undefined}
            title={compact ? `${nameOf(key)}: ${STATE_WORDS[state] ?? state}` : undefined}
          >
            <span className="stepper-dot" aria-hidden="true" />
            <span className={compact ? "stepper-label sr-only" : "stepper-label"}>{nameOf(key)}</span>
            {note && <span className="stepper-note">{note}</span>}
            <span className="sr-only">: {STATE_WORDS[state] ?? state}</span>
          </li>
        );
      })}
    </ol>
  );
}

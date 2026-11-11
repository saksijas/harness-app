// 083 T6: a task's pipeline as the Stepper's steps, read from the stage the
// server already sends (TaskOut.stage, web/task_stage.py); no new API.
//
// A delivery (and a composed task) reads Plan → Approve → Build → Check →
// Review → PR. The server has five stages: its "plan" stage holds both the
// plan step and the plan gate, so Approve is derived:
//   reason plan_gate            → Plan done, Approve blocked (waits for you)
//   plan done                   → Approve done (the gate passed)
//   otherwise                   → Approve todo
// Every other stage maps its state: done → done, current → current,
// failed → blocked, waiting or skipped → todo; a current stage whose reason
// is a question or a stop (question, cap, budget, stalled, error) is blocked.
// A manual task is its one stage; a stack review is one step per PR, then the
// whole stack (the server's order).
import type { Stage } from "../api/types";
import type { Step, StepState } from "../components/ui";

const DELIVERY = ["plan", "approve", "build", "check", "review", "pr"] as const;
const NAMES: Record<string, string> = {
  plan: "Plan", approve: "Approve", build: "Build", check: "Check", review: "Review", pr: "PR",
};
/** Reasons that stop the current stage until someone acts. */
const BLOCKING = new Set(["plan_gate", "question", "cap", "budget", "stalled", "error"]);

function nameOf(key: string): string {
  if (key.startsWith("pr:")) return `PR #${key.slice(3)}`;
  if (key === "stack") return "Whole stack";
  return NAMES[key] ?? key;
}

function stateOf(server: string | undefined, blocked: boolean): StepState {
  switch (server) {
    case "done":
      return "done";
    case "current":
      return blocked ? "blocked" : "current";
    case "failed":
      return "blocked";
    default:
      return "todo"; // waiting, skipped, or a stage the server did not send
  }
}

export function pipelineSteps(stage: Stage): Step[] {
  const blocked = BLOCKING.has(stage.reason);
  if (stage.kind !== "delivery") {
    return Object.entries(stage.states).map(([key, state]) => ({
      key,
      label: nameOf(key),
      state: stateOf(state, blocked),
    }));
  }
  const s = stage.states as Record<string, string | undefined>;
  const gate = stage.reason === "plan_gate";
  return DELIVERY.map((key) => {
    let state: StepState;
    if (key === "plan") state = gate ? "done" : stateOf(s.plan, blocked);
    else if (key === "approve") state = gate ? "blocked" : s.plan === "done" ? "done" : "todo";
    else state = stateOf(s[key], blocked);
    return { key, label: NAMES[key]!, state };
  });
}

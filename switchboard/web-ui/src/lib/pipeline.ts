// 083 T6: a task's pipeline as the Stepper's steps, read from the stage the
// server already sends (TaskOut.stage, web/task_stage.py); no new API.
//
// A delivery (and a composed task) reads Plan → Approve → Build → Check →
// Review → PR. The server has five stages: its "plan" stage holds both the
// plan step and the plan gate, so Approve is derived:
//   reason plan_gate            → Plan done, Approve blocked (waits for you)
//   plan done                   → Approve done (the gate passed)
//   otherwise                   → Approve todo
// Every other stage maps its state: done → done; current → current, or
// blocked when the reason waits on someone (question, cap, budget, stalled,
// error); failed → blocked only on the current stage (it needs the operator),
// todo behind or ahead of it (a correction round will run it again);
// waiting → todo.
// A stopped task (reason cancelled or manual: cancelled, or handed over to be
// finished by hand) marks the stage it halted on (stage.current) "stopped";
// the stages it never finished read todo.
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
/** Reasons a task stopped for good. */
const STOPPED = new Set(["cancelled", "manual"]);

function nameOf(key: string): string {
  if (key.startsWith("pr:")) return `PR #${key.slice(3)}`;
  if (key === "stack") return "Whole stack";
  return NAMES[key] ?? key;
}

export function pipelineSteps(stage: Stage): Step[] {
  const blocked = BLOCKING.has(stage.reason);
  const stopped = STOPPED.has(stage.reason);
  const s = stage.states as Record<string, string | undefined>;
  // a manual task's one stage is its current one
  const here = stage.kind === "manual" ? Object.keys(s)[0] : stage.current;
  const stateOf = (key: string): StepState => {
    const server = s[key];
    if (server === "done") return "done";
    if (stopped) return key === here && server !== "done" ? "stopped" : "todo";
    if (server === "current") return blocked ? "blocked" : "current";
    if (server === "failed") return key === here ? "blocked" : "todo";
    return "todo"; // waiting, skipped, or a stage the server did not send
  };
  if (stage.kind !== "delivery") {
    return Object.keys(s).map((key) => ({ key, label: nameOf(key), state: stateOf(key) }));
  }
  const gate = stage.reason === "plan_gate";
  return DELIVERY.map((key) => {
    let state: StepState;
    if (key === "plan") state = gate ? "done" : stateOf("plan");
    else if (key === "approve") state = gate ? "blocked" : s.plan === "done" ? "done" : "todo";
    else state = stateOf(key);
    return { key, label: NAMES[key]!, state };
  });
}

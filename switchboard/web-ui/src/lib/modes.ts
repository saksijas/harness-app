import type { NewTask, Persona } from "../api/types";

export const MODES = [
  { value: "code", label: "Code", help: "Makes the change in its own copy of the repo and commits it" }, // repolish Task 7
  { value: "plan", label: "Plan", help: "Investigates and proposes, changes nothing" }, // repolish Task 7
  { value: "review", label: "Review", help: "Reads a PR and comments" }, // repolish Task 7
  // M4b Task 16: the mode now opens the stack-review request.
  {
    value: "review_stack",
    label: "Review stack",
    help: "Reviews an existing stack of pull requests, bottom first, one PR at a time and then as a whole. Read-only: nothing is posted to GitHub.",
  },
  // M4 Task 19 (031 Task 14: a composed task; B replaced Deliver's recipe).
  {
    value: "deliver",
    label: "Deliver",
    help: "The orchestrator composes it: the agents that plan, build and review it, the plan you approve, and the pull request Switchboard opens.",
  },
] as const satisfies readonly { value: NewTask["mode"]; label: string; help: string }[];

export type Mode = (typeof MODES)[number]["value"];

/** Mirrors core/persona_resolve.py MODE_ROLE. */
const MODE_ROLE: Record<Mode, string> = {
  code: "build",
  plan: "plan",
  review: "review",
  review_stack: "review_stack",
  deliver: "build",
};

/** Modes the server runs read-only whatever the persona says; with no persona
 * at all the server refuses them. */
export const READ_ONLY_MODES: readonly Mode[] = ["plan", "review", "review_stack"];

export const modeRole = (mode: Mode): string => MODE_ROLE[mode];

// 031 Task 14: a delivery's three persona slots went with Deliver (the
// orchestrator picks a composed task's agents).

/** Mirrors the server's `compatible`: the mode's role, or qa for code/deliver.
 * P5a final: never Scout (`improve_only`), which Core starts on spare quota
 * only, so it can't become a task's or a delivery's (default) persona. */
export function personasForMode(personas: Persona[], mode: Mode): Persona[] {
  return personas.filter(
    (p) =>
      !p.archived &&
      !p.improve_only &&
      !p.pair_only && // Pair Task 8
      (p.role === MODE_ROLE[mode] || (p.role === "qa" && (mode === "code" || mode === "deliver"))),
  );
}

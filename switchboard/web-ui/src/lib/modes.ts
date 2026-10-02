import type { NewTask, Persona } from "../api/types";

export const MODES = [
  { value: "code", label: "Code", help: "A builder implements it in its own worktree and commits." },
  { value: "plan", label: "Plan", help: "A planner writes a plan. It cannot change source; notes go under .switchboard/." },
  { value: "review", label: "Review", help: "A reviewer reads the branch and writes findings. It cannot change source." },
  { value: "review_stack", label: "Review stack", help: "Reviews dependent branches as one change. It cannot change source." },
  { value: "deliver", label: "Deliver", help: "Plan, build and review in one flow (the flow arrives later; today it builds)." },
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

/** Mirrors the server's `compatible`: the mode's role, or qa for code/deliver. */
export function personasForMode(personas: Persona[], mode: Mode): Persona[] {
  return personas.filter(
    (p) =>
      !p.archived &&
      (p.role === MODE_ROLE[mode] || (p.role === "qa" && (mode === "code" || mode === "deliver"))),
  );
}

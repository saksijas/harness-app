import type { NewTask, Persona } from "../api/types";

export const MODES = [
  { value: "code", label: "Code", help: "A builder implements it in its own worktree and commits." },
  { value: "plan", label: "Plan", help: "A planner writes a plan. It cannot change source; notes go under .switchboard/." },
  { value: "review", label: "Review", help: "A reviewer reads the branch and writes findings. It cannot change source." },
  // M4b Task 16: the mode now opens the stack-review request.
  {
    value: "review_stack",
    label: "Review stack",
    help: "Reviews an existing stack of pull requests, bottom first, one PR at a time and then as a whole. Read-only: nothing is posted to GitHub.",
  },
  // M4 Task 19: the real recipe.
  {
    value: "deliver",
    label: "Deliver",
    help: "A planner writes a plan you approve; then a builder implements it, Switchboard validates it, a reviewer on another account reviews it, and Switchboard opens one pull request.",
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

// M4 Task 19: a delivery's three persona slots. Mirrors
// workflow/intake.py ROLE_MODES (plan -> plan, build -> code, review ->
// review) and its default: the role's first persona in creation order.
export type DeliveryRole = "plan" | "build" | "review";
export const DELIVERY_ROLES: readonly { role: DeliveryRole; label: string; mode: Mode }[] = [
  { role: "plan", label: "Plan persona", mode: "plan" },
  { role: "build", label: "Build persona", mode: "code" },
  { role: "review", label: "Review persona", mode: "review" },
];

export function personasForRole(personas: Persona[], role: DeliveryRole): Persona[] {
  const mode = DELIVERY_ROLES.find((r) => r.role === role)?.mode ?? "code";
  return personasForMode(personas, mode);
}
// end M4 Task 19

/** Mirrors the server's `compatible`: the mode's role, or qa for code/deliver. */
export function personasForMode(personas: Persona[], mode: Mode): Persona[] {
  return personas.filter(
    (p) =>
      !p.archived &&
      (p.role === MODE_ROLE[mode] || (p.role === "qa" && (mode === "code" || mode === "deliver"))),
  );
}

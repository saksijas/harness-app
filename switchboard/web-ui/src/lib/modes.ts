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

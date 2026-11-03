// 050 Task 3 (spec 2026-11-03-048-050 §5; plan Q3): the card's pure pieces.
// Core writes the card's sentences and decides which actions apply; this
// names the stop kind and turns the actions into button props.
import type { components } from "../api/schema";

type S = components["schemas"];
export type Situation = S["SituationOut"];
export type WhyStopped = S["WhyStoppedOut"];
export type SituationAction = S["SituationActionOut"];
export type ActionName = SituationAction["name"];

export const ACTION_LABELS: Record<ActionName, string> = {
  retry: "Retry",
  resume: "Resume",
  start_over: "Start over",
};
const ORDER: ActionName[] = ["retry", "resume", "start_over"];

export function kindChip(kind: WhyStopped["kind"]): { text: string; tone: "bad" | "warn" | "muted" } {
  switch (kind) {
    case "failed":
      return { text: "Failed", tone: "bad" };
    case "stalled":
      return { text: "Stalled", tone: "bad" };
    case "paused":
      return { text: "Paused", tone: "warn" };
    default:
      return { text: "Stopped", tone: "muted" };
  }
}

export interface CardButton {
  name: ActionName;
  label: string;
  disabled: boolean;
  title: string | undefined;
}

/** The card's buttons, Retry, Resume, Start over, as the API offers them. */
export function cardButtons(actions: SituationAction[]): CardButton[] {
  return [...actions]
    .sort((a, b) => ORDER.indexOf(a.name) - ORDER.indexOf(b.name))
    .map((a) => ({
      name: a.name,
      label: ACTION_LABELS[a.name],
      disabled: !a.enabled,
      title: a.enabled ? undefined : (a.why_not ?? undefined),
    }));
}

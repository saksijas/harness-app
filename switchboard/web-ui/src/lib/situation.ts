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
    case "limit": // 057: a usage limit waits for its reset; never a failure
      return { text: "Usage limit", tone: "warn" };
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

// 050 Task 7: each action's confirm (Core runs it after the confirm)
export const CONFIRMS: Record<ActionName, { title: string; consequence: string; confirmLabel: string }> = {
  retry: {
    title: "Retry this task?",
    consequence: "The failed part runs again on the same branch, told why it failed.",
    confirmLabel: "Retry",
  },
  resume: {
    title: "Resume this task?",
    consequence: "It continues where it stopped, in the same session when it can.",
    confirmLabel: "Resume",
  },
  start_over: {
    title: "Start this task over?",
    consequence: "A new task starts from fresh main; this one is cancelled and its open PRs are closed.",
    confirmLabel: "Start over",
  },
};

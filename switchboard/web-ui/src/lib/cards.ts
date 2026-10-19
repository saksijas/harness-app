// Pair Task 16: the card's words (sb/web/cards.py makes the card).
import type { Card, CardStep } from "../api/types";
import type { Tone } from "./status";

/** "4m", "2h", "3d"; "now" under a minute. */
export function ageText(seconds: number): string {
  if (seconds < 60) return "now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

/** "app · sb/t_x-add-login · 4m" (no branch: "app · 4m"). The age is the
 * server's at read time; `_now` is kept for callers that pass a clock. */
export function cardMeta(card: Card, _now?: Date): string {
  return [card.repo, card.branch, ageText(card.age_seconds)].filter(Boolean).join(" · ");
}

/** "Build · round 2"; "Plan" when the step has no cycle. The data is the
 * Deliver cycle (`workflows.cycles_used`, S9); the word is "round", the
 * dashboard's word for it ("round 2 of 5"): "cycle" is one of the internal
 * words the first screen never shows (e2e/p2e.spec.ts). */
export function stepLine(step: CardStep): string {
  return step.cycle === null || step.cycle === undefined ? step.label : `${step.label} · round ${step.cycle}`;
}

/** The state in words, for the dot's label: a red dot reads "Stopped". */
export function stateWord(card: Pick<Card, "state" | "dot">): string {
  if (card.dot === "danger") return "Stopped";
  return { needs_you: "Needs you", working: "Working", done: "Done", idle: "Idle" }[card.state];
}

/** A child's dot in words (a child card has no state of its own). */
export function dotWord(dot: Tone): string {
  return { attention: "Needs you", danger: "Stopped", working: "Working", success: "Done", neutral: "Idle" }[dot];
}

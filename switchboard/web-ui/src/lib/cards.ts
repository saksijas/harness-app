// Pair Task 16: the card's words (sb/web/cards.py makes the card).
import type { Card, CardStep } from "../api/types";
import { usd } from "../api/spend"; // 037 Task 1
import type { Tone } from "./status";

/** "4m", "2h", "3d"; "now" under a minute. */
export function ageText(seconds: number): string {
  if (seconds < 60) return "now";
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
  return `${Math.floor(seconds / 86400)}d`;
}

/** "app · sb/t_x-add-login · 4m" (no branch: "app · 4m"; on the board, " · $4.20" when the task has a known cost). The age is the
 * server's at read time; `_now` is kept for callers that pass a clock. */
export function cardMeta(card: Card, _now?: Date): string {
  // 037 Task 1: the board's cards end with what the task has cost (none: no price)
  const cost = card.cost_usd == null ? null : usd(card.cost_usd);
  return [card.repo, card.branch, ageText(card.age_seconds), cost].filter(Boolean).join(" · ");
}

/** "Build · round 2"; "Plan" when the step has no cycle. The data is the
 * Deliver cycle (`workflows.cycles_used`, S9); the word is "round", the
 * dashboard's word for it ("round 2 of 5"): "cycle" is one of the internal
 * words the first screen never shows (e2e/p2e.spec.ts). */
export function stepLine(step: CardStep): string {
  return step.cycle === null || step.cycle === undefined ? step.label : `${step.label} · round ${step.cycle}`;
}

// Pair Task 11 fix round 1
/** "Waiting for capacity until 14:30" (local time) for a run that waits
 * quietly for its account's reset, "until Thu 14:30" when the reset is not
 * today (fix round 2); null otherwise. */
export function waitingLine(card: Pick<Card, "waiting_until">, now: Date = new Date()): string | null {
  if (!card.waiting_until) return null;
  const at = new Date(card.waiting_until);
  if (Number.isNaN(at.getTime())) return "Waiting for capacity";
  const time = at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const day = at.toDateString() === now.toDateString() ? "" : `${at.toLocaleDateString([], { weekday: "short" })} `;
  return `Waiting for capacity until ${day}${time}`;
}
// end Pair Task 11

/** The state in words, for the dot's label: a red dot reads "Stopped". */
export function stateWord(card: Pick<Card, "state" | "dot"> & Partial<Pick<Card, "waiting_until">>): string {
  if (card.dot === "danger") return "Stopped";
  if (card.waiting_until) return "Waiting for capacity"; // Pair Task 11 fix round 1
  return { needs_you: "Needs you", working: "Working", done: "Done", idle: "Idle" }[card.state];
}

/** A child's dot in words (a child card has no state of its own). */
export function dotWord(dot: Tone): string {
  return { attention: "Needs you", danger: "Stopped", working: "Working", success: "Done", neutral: "Idle" }[dot];
}

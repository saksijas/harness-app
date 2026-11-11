// 083 T4: Home's Needs you is an inbox, so the rows that block the most come
// first. Existing data only: the rank comes from the card's primary action and dot.
//   0 plan gate          primary.action "approve"
//   1 question or ask    "answer", "allow_push", "deny_push"
//   2 failed check       dot "danger"
//   3 PR ready           "open_pr"
//   4 the rest           (running and done cards are other columns, listed after)
import type { Card } from "../api/types";

export type NeedsKind = "gate" | "question" | "failed" | "pr" | "other";

export const NEEDS_LABEL: Record<NeedsKind, string> = {
  gate: "Plan to approve",
  question: "Question",
  failed: "Check failed",
  pr: "PR ready",
  other: "Needs a look",
};
const ORDER: NeedsKind[] = ["gate", "question", "failed", "pr", "other"];

export function needsKind(card: Card): NeedsKind {
  const a = card.primary.action;
  if (a === "approve") return "gate";
  if (a === "answer" || a === "allow_push" || a === "deny_push") return "question";
  if (card.dot === "danger") return "failed";
  if (a === "open_pr") return "pr";
  return "other";
}

/** A copy of `cards` ranked; the API's order stays inside a rank (the sort is stable). */
export function rankNeedsYou(cards: readonly Card[]): Card[] {
  return [...cards].sort((a, b) => ORDER.indexOf(needsKind(a)) - ORDER.indexOf(needsKind(b)));
}

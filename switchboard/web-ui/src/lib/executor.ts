// M5 final fix C: how the dashboard words what the executor API sends. These
// are display mappings only (the API is unchanged, and every value stays text):
// friendly names for the graph's two special positions, the unavailable reason
// without its repeated prefix, whether a Python delivery fell back from
// LangGraph, the setting's reason as the operator knows it, and a short id.
// Nothing here depends on the exact wording of a reason: a prefix that is not
// recognised leaves the reason whole.
import type { Executor } from "../api/types";

export const END = "__end__";
export const AWAIT = "await_outcome";

/** A graph position as the chip reads it: the two specials get plain words,
 * every phase (and anything unknown) is as sent. */
export function nodeLabel(node: string): string {
  if (node === AWAIT) return "waiting for an outcome";
  if (node === END) return "finished";
  return node;
}

// "the langgraph executor is not available: ", "langgraph unavailable: ",
// "the LangGraph executor is unavailable: " (the server's wordings, old and new).
const PREFIX =
  /^(?:the\s+)?langgraph(?:\s+executor)?\s+(?:is\s+)?(?:not\s+available|unavailable)(?:\s+in\s+this\s+daemon)?\s*:\s*/i;

/** An unavailable reason without the "LangGraph unavailable:" lead the chip
 * already says. A reason in any other wording, or one that is only a prefix,
 * is returned as sent. */
export function unavailableCause(reason: string): string {
  const rest = reason.replace(PREFIX, "");
  return rest.trim() === "" ? reason : rest;
}

/** A Python delivery admitted on Python because LangGraph's acceptance failed
 * (or it had no graph): the admission reason names LangGraph and says it was
 * unavailable. A chosen Python ("setting"), a legacy row (no reason,
 * "default"), a reason that only mentions LangGraph and every LangGraph
 * delivery are not fallbacks. The test is loose on purpose (the server
 * rewords these reasons), so the chip follows the wording, not the other way. */
export function fellBackToPython(executor: Executor | null | undefined): boolean {
  if (!executor || executor.name !== "python") return false;
  const reason = executor.reason ?? "";
  return /langgraph/i.test(reason) && /unavailable|not available|no graph|not in this daemon|failed/i.test(reason);
}

/** The setting's reason as the operator reads it: the API's "setting" means
 * "because `delivery.executor` says so". Only that exact word is mapped. */
export function reasonLabel(reason: string): string {
  return reason === "setting" ? "delivery.executor" : reason;
}

/** The first eight characters of an id (a save's UUID on a phone). */
export function shortId(id: string): string {
  return id.slice(0, 8);
}

/** Whether a reason already points the operator at `switchboard doctor`. */
export function mentionsDoctor(reason: string): boolean {
  return /doctor/i.test(reason);
}
// end M5 final fix C

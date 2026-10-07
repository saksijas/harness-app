/** Optimistic sends. A message appears the moment it is sent ("sending"),
 * stays as the server's copy has not arrived ("posted"), and goes when the
 * conversation holds one more message with those words than it did at send
 * time. A failed send keeps its text for Retry. */

export type SendStatus = "sending" | "posted" | "failed";

export interface Send {
  id: string;
  text: string;
  /** ISO instant of the click. */
  at: string;
  status: SendStatus;
  error?: string;
  /** How many of the operator's messages with these words came before it
   * (on the server, or sent earlier and not yet recorded). */
  baseline: number;
  /** Epoch ms when the POST was accepted. */
  postedAt?: number;
}

interface Known {
  text: string;
  direction?: string;
}

export const POSTED_GRACE_MS = 60_000;

export function newSend(id: string, text: string, at: string, known: (Known | Send)[]): Send {
  const baseline = known.filter((k) => {
    if (k.text !== text) return false;
    if ("status" in k) return k.status !== "failed";
    return k.direction === "user_to_orch";
  }).length;
  return { id, text, at, status: "sending", baseline };
}

export const sendPosted = (s: Send, nowMs: number): Send => ({
  ...s,
  status: "posted",
  error: undefined,
  postedAt: nowMs,
});

export const sendFailed = (s: Send, error: string): Send => ({ ...s, status: "failed", error });

export const retrySend = (s: Send): Send => ({ ...s, status: "sending", error: undefined });

/** Drop the posted sends the server now shows (one for one), and those the
 * server never showed within a minute. */
export function reconcileSends(
  sends: Send[],
  messages: { direction: string; text: string }[],
  nowMs: number,
): Send[] {
  const seen = new Map<string, number>();
  for (const m of messages) {
    if (m.direction === "user_to_orch") seen.set(m.text, (seen.get(m.text) ?? 0) + 1);
  }
  return sends.filter((s) => {
    if (s.status !== "posted") return true;
    if (nowMs - (s.postedAt ?? nowMs) >= POSTED_GRACE_MS) return false;
    return (seen.get(s.text) ?? 0) <= s.baseline;
  });
}

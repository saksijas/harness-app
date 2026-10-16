/** Optimistic sends. A message appears the moment it is sent ("sending"),
 * stays as the server's copy has not arrived ("posted"), and goes when the
 * conversation holds one more message with those words than it did at send
 * time. A failed send keeps its text for Retry.
 *
 * attachments Task 5: "those words" are the text plus the attached files'
 * ids, so two image-only sends (empty text) are never one. */

export type SendStatus = "sending" | "posted" | "failed";

export interface SentFile {
  id: string;
  name: string;
}

export interface Send {
  id: string;
  text: string;
  /** attachments Task 5: the staged files it sends. */
  attachments: SentFile[];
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
  attachments?: { id: string }[] | null;
}

export const POSTED_GRACE_MS = 60_000;

/** What matches a send with the server's copy: its text and its files. */
export const sendKey = (text: string, files: { id: string }[] | null | undefined) =>
  JSON.stringify([text, (files ?? []).map((f) => f.id).sort()]);

export function newSend(
  id: string,
  text: string,
  at: string,
  known: (Known | Send)[],
  attachments: SentFile[] = [],
): Send {
  const key = sendKey(text, attachments);
  const baseline = known.filter((k) => {
    if (sendKey(k.text, k.attachments) !== key) return false;
    if ("status" in k) return k.status !== "failed";
    return k.direction === "user_to_orch";
  }).length;
  return { id, text, attachments, at, status: "sending", baseline };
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
  messages: { direction: string; text: string; attachments?: { id: string }[] | null }[],
  nowMs: number,
): Send[] {
  const seen = new Map<string, number>();
  for (const m of messages) {
    if (m.direction !== "user_to_orch") continue;
    const key = sendKey(m.text, m.attachments);
    seen.set(key, (seen.get(key) ?? 0) + 1);
  }
  return sends.filter((s) => {
    if (s.status !== "posted") return true;
    if (nowMs - (s.postedAt ?? nowMs) >= POSTED_GRACE_MS) return false;
    return (seen.get(sendKey(s.text, s.attachments)) ?? 0) <= s.baseline;
  });
}

/** The newest orchestrator reply the reader has seen, kept in this browser
 * only (a per-viewer convenience: it can be missing, blocked or cleared, so
 * every access is guarded and the chat works without it). */
const KEY = "switchboard.chat.seen";

/** Epoch ms of the newest reply seen, or null (first visit, or no storage). */
export function readSeen(): number | null {
  try {
    const raw = window.localStorage.getItem(KEY);
    const ms = raw === null ? Number.NaN : Number(raw);
    return Number.isFinite(ms) ? ms : null;
  } catch {
    return null;
  }
}

export function writeSeen(ms: number): void {
  try {
    window.localStorage.setItem(KEY, String(ms));
  } catch {
    // no storage: the chat opens at the newest message next time
  }
}

export const SEEN_KEY = KEY;

// M4b Task 16: stack-review helpers for the request form and the review page.
import type { StackFinding, StackReview, StackSnapshot } from "../api/types";

/** Mirrors workflow/stack/urls.py split_items: whitespace or commas
 * separate links; Telegram's <...> around a link is dropped. */
export function splitUrls(text: string): string[] {
  return text
    .trim()
    .split(/[\s,]+/)
    .map((w) => w.trim().replace(/^</, "").replace(/>$/, ""))
    .filter(Boolean);
}

// The number of a GitHub PR link (the server checks the link in full).
const PR_NUMBER = /^https:\/\/github\.com\/[^/]+\/[^/]+\/pull\/([1-9][0-9]{0,8})(?:[/?#]|$)/;

export function prNumber(word: string): number | null {
  const m = PR_NUMBER.exec(word);
  return m ? Number(m[1]) : null;
}

/** `#11 → #12 → #13`; a word that is not a PR link shows as itself. */
export function previewLabel(words: string[]): string {
  return words.map((w) => {
    const n = prNumber(w);
    return n === null ? w : `#${n}`;
  }).join(" → ");
}

/** The pasted links in the suggested order, one per line. Links the
 * suggestion does not name keep their order after the others; nothing is
 * added. */
export function reorder(text: string, order: number[]): string {
  const words = splitUrls(text);
  const used = new Set<number>();
  const first: string[] = [];
  for (const n of order) {
    const i = words.findIndex((w, k) => !used.has(k) && prNumber(w) === n);
    if (i >= 0) {
      used.add(i);
      first.push(words[i] as string);
    }
  }
  const rest = words.filter((_, k) => !used.has(k));
  return [...first, ...rest].join("\n");
}

/** Ruling S6: a link only to https://github.com/ (anything else, null
 * included, is shown as text). */
export function isGithubUrl(url: string | null | undefined): url is string {
  if (typeof url !== "string" || !url.startsWith("https://github.com/")) return false;
  try {
    const u = new URL(url);
    return u.protocol === "https:" && u.host === "github.com" && u.username === "" && u.password === "";
  } catch {
    return false;
  }
}

export const shortSha = (sha: string): string => sha.slice(0, 7);

/** Blocking packets by severity (notes and unknown severities not counted). */
export function counts(findings: StackFinding[]): { critical: number; important: number } {
  let critical = 0;
  let important = 0;
  for (const f of findings) {
    if (f.kind === "note") continue;
    if (f.severity === "Critical") critical += 1;
    else if (f.severity === "Important") important += 1;
  }
  return { critical, important };
}

/** "No blocking findings" / "Changes suggested: 1 critical, 1 important";
 * null before a verdict. */
export function verdictLine(verdict: string | null, findings: StackFinding[]): string | null {
  if (!verdict) return null;
  const c = counts(findings);
  const parts = [
    c.critical ? `${c.critical} critical` : "",
    c.important ? `${c.important} important` : "",
  ].filter(Boolean);
  if (parts.length) return `Changes suggested: ${parts.join(", ")}`;
  return verdict === "approved" ? "No blocking findings" : "Changes suggested";
}

const STEP_LABELS: Record<string, string> = {
  pending: "waiting",
  waiting_capacity: "waiting",
  waiting: "waiting",
  running: "reviewing",
  succeeded: "reviewed",
};

export const stepLabel = (state: string | null): string =>
  state === null ? "waiting" : (STEP_LABELS[state] ?? state);

/** Changes that make a snapshot stale (freshness.STALE_FIELDS); a state
 * change alone (a PR merged or closed) is not "changed" (M4b final fix 11). */
const STALE_FIELDS = new Set(["head", "base"]);

/** The PRs a stale snapshot's head or base changes name, each once, in order. */
export function changedPrs(snapshot: StackSnapshot): number[] {
  const seen: number[] = [];
  for (const c of snapshot.changes) {
    if (!STALE_FIELDS.has(String(c.field))) continue;
    const n = c.pr;
    if (typeof n === "number" && !seen.includes(n)) seen.push(n);
  }
  return seen;
}

export function freshnessLabel(snapshot: StackSnapshot): string {
  if (snapshot.freshness === "unknown") return "could not check";
  if (snapshot.freshness !== "stale") return snapshot.freshness;
  const prs = changedPrs(snapshot);
  return prs.length ? `stale: ${prs.map((n) => `#${n}`).join(", ")} changed` : "stale";
}

/** Workflow statuses in which the review still moves by itself. */
const MOVING = new Set(["active", "waiting_operator"]);

/** The review page's poll: every 5 s while its snapshot's workflow runs. */
export function pollMs(review: StackReview | undefined): number | false {
  const status = review?.snapshot?.workflow_status;
  return status && MOVING.has(status) ? 5000 : false;
}
// end M4b Task 16

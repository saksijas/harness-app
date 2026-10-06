// M4R Task 13: what the dashboard and Telegram (switchboard/channels/render.py)
// say the same way about stalls, caps and hooks: the action labels of a
// question's label set, Extend's percent, and cap numbers with their units.
// Every value here is Core's (numbers, identifiers, Core-written details);
// agent and hook text is rendered elsewhere, as text.
import actionLabels from "../../../src/switchboard/channels/action_labels.json";

/** The one action-label table, shared with Telegram (render.py reads it). */
export const ACTION_LABELS: Record<string, string> = actionLabels;

const LABEL_SET = /^[a-z][a-z_]{0,39}$/;
const IDENT = /^[a-z][a-z_]{0,39}$/;
const ALIAS = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;
const PERCENT = "{percent}";

type Body = Record<string, unknown>;

/** The body's own label set (`labels: "stall"` reads `stall.<action>`). */
export function labelSet(body: Body | undefined): string | undefined {
  const value = body?.labels;
  return typeof value === "string" && LABEL_SET.test(value) ? value : undefined;
}

function percentOf(body: Body | undefined): number | undefined {
  const extend = body?.extend;
  const value =
    extend && typeof extend === "object" ? (extend as Record<string, unknown>).percent : undefined;
  return typeof value === "number" && Number.isInteger(value) && value > 0 && value <= 1000
    ? value
    : undefined;
}

/** An action's label as Telegram shows it (render.labelled): the workflow
 * kind's own (`review_stack.cancel`), the body's label set
 * (`stall.retry_step`), then the shared one; `{percent}` filled from the
 * body's Extend, or " by {percent}%" dropped. `fallback` for an action with
 * no label (the raw name by default). */
export function labelFor(
  action: string,
  { kind, body, fallback }: { kind?: string; body?: Body; fallback?: string } = {},
): string {
  for (const prefix of [kind, labelSet(body)]) {
    let text = prefix ? ACTION_LABELS[`${prefix}.${action}`] : undefined;
    if (text === undefined) continue;
    if (text.includes(PERCENT)) {
      const percent = percentOf(body);
      text =
        percent === undefined
          ? text.replace(` by ${PERCENT}%`, "")
          : text.replaceAll(PERCENT, String(percent));
      if (text.includes(PERCENT)) continue;
    }
    return text;
  }
  const plain = ACTION_LABELS[action];
  if (plain !== undefined && !plain.includes(PERCENT)) return plain;
  return fallback ?? action;
}

export function ident(value: unknown): string | undefined {
  return typeof value === "string" && IDENT.test(value) ? value : undefined;
}

export function alias(value: unknown): string | undefined {
  return typeof value === "string" && ALIAS.test(value) ? value : undefined;
}

export function num(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

// --- numbers, as render.py writes them -----------------------------------

const en = (value: number, digits: number, min = 0) =>
  value.toLocaleString("en-US", { minimumFractionDigits: min, maximumFractionDigits: digits });

/** Tokens: millions with one decimal from 1,000,000 ("1.3M"), else whole with
 * separators ("100,000"). M4R final fix P: from 100,000 a 100k cap read
 * "0.1M of 0.1M". Keep in sync with `_TOKENS_IN_MILLIONS` in render.py. */
export function tokens(value: number): string {
  return value >= 1_000_000 ? `${en(value / 1_000_000, 1, 1)}M` : en(Math.round(value), 0);
}

/** Minutes with at most one decimal ("42.5", "180"). */
export function minutes(value: number): string {
  return en(value, 1);
}

export function usd(value: number): string {
  return `$${en(value, 2, 2)}`;
}

export type CapKind = "minutes" | "tokens" | "cost_usd";
export const CAP_KINDS: CapKind[] = ["minutes", "tokens", "cost_usd"];

/** A value with its unit: "1.3M tokens", "42.5 min", "$6.20". */
export function amount(kind: CapKind, value: number): string {
  if (kind === "tokens") return `${tokens(value)} tokens`;
  if (kind === "minutes") return `${minutes(value)} min`;
  return usd(value);
}

/** Used against the cap: "1.3M of 1.0M tokens", "181 of 180 min",
 * "$6.20 of $60.00"; "(no cap)" when that cap is off. `unit: false` drops
 * the tokens unit (the label says it). */
export function pair(kind: CapKind, used: number, cap: number | null | undefined, unit = true): string {
  if (cap === null || cap === undefined) return `${amount(kind, used)} (no cap)`;
  if (kind === "tokens") return `${tokens(used)} of ${tokens(cap)}${unit ? " tokens" : ""}`;
  if (kind === "minutes") return `${minutes(used)} of ${minutes(cap)} min`;
  return `${usd(used)} of ${usd(cap)}`;
}

export const CAP_WORDS: Record<CapKind, string> = {
  minutes: "Agent-time cap",
  tokens: "Token cap",
  cost_usd: "Cost cap",
};

// stalls.step_label: its own words, then workflow/kinds.STEP_LABELS.
const STEP_WORDS: Record<string, string> = {
  plan: "Plan",
  build: "Build",
  review: "Review",
  stack_gate: "Agent-config gate",
  review_pr: "PR review",
  review_combined: "Whole-stack review",
};

/** How the operator reads a step kind ("Build"); a manual run has none. */
export function stepWord(kind: unknown): string {
  const k = ident(kind);
  if (!k) return "Manual run";
  return STEP_WORDS[k] ?? k.charAt(0).toUpperCase() + k.slice(1);
}
// end M4R Task 13

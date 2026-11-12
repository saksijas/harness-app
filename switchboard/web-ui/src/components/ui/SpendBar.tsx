// 086 T6 (spec §6, R42-R44): used against a cap. A cap of 0 or none is "no cap"
// and no bar. The fill is neutral below 80 %; at 80 % and up it is attention
// with the icon and the words "Near cap"; at 100 % and up it is danger with
// "Over cap". The fill is clamped to the track, the numbers are not.
import type { ReactNode } from "react";
import { NamedIcon } from "../icons";
import { TONE_ICON } from "./tone";

export const NEAR_CAP = 0.8;

// 086 T9: "unknown" is a used value that is not a number we can draw (NaN,
// infinite or negative): it reads as 0, shows no bar and no "ok" state.
export type SpendState = "none" | "unknown" | "ok" | "near" | "over";

export function spendState(used: number, cap: number | null | undefined): SpendState {
  if (typeof cap !== "number" || !Number.isFinite(cap) || cap <= 0) return "none";
  if (!Number.isFinite(used) || used < 0) return "unknown"; // 086 T9
  if (used >= cap) return "over";
  return used >= cap * NEAR_CAP ? "near" : "ok";
}

const WORD: Record<SpendState, string> = { none: "no cap", unknown: "", ok: "", near: "Near cap", over: "Over cap" };

export function SpendBar({
  label,
  used,
  cap,
  format,
  note,
  incomplete,
}: {
  label: string;
  used: number;
  cap: number | null | undefined;
  format: (n: number) => string;
  /** Extra words after the numbers, e.g. "(extended by 10.0M)". */
  note?: ReactNode;
  /** The usage has no price: true for the default words, or a string for Core's own. */
  incomplete?: boolean | string;
}) {
  const state = spendState(used, cap);
  const capped = state !== "none";
  // 086 T9: an odd used value reads as 0, and the bar is hidden (no misleading "ok")
  const shown = Number.isFinite(used) && used > 0 ? used : 0;
  const drawn = capped && state !== "unknown";
  const max = cap as number;
  const pct = drawn ? Math.max(0, Math.min(100, Math.round((shown / max) * 100))) : 0;
  const tone = state === "over" ? "danger" : state === "near" ? "attention" : null;
  const value = capped ? `${format(shown)} of ${format(max)}` : `${format(shown)} · no cap`;
  const flagged = WORD[state] && capped ? `${value}, ${WORD[state].toLowerCase()}` : value;
  const text = typeof note === "string" || typeof note === "number" ? `${flagged} ${note}` : flagged; // 086 T9
  const missing = incomplete ? (typeof incomplete === "string" ? incomplete : "Some usage has no price") : null;
  return (
    <div className="ui-spend" data-state={state}>
      <p className="ui-spend-line">
        <span className="ui-spend-label">{label}</span>
        <span className="ui-spend-value">
          {value}
          {note ? <> {note}</> : null}
        </span>
        {tone && (
          <span className="ui-spend-flag" data-tone={tone}>
            <span aria-hidden="true">
              <NamedIcon name={TONE_ICON[tone]} size={12} />
            </span>
            {WORD[state]}
          </span>
        )}
      </p>
      {drawn && (
        <div
          className="ui-spend-track"
          role="meter"
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={max}
          aria-valuenow={Math.min(shown, max)}
          aria-valuetext={text}
        >
          <div className="ui-spend-fill" style={{ width: `${pct}%` }} />
        </div>
      )}
      {missing && <p className="ui-spend-missing">{missing}</p>}
    </div>
  );
}

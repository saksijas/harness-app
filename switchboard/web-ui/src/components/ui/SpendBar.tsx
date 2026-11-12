// 086 T6 (spec §6, R42-R44): used against a cap. A cap of 0 or none is "no cap"
// and no bar. The fill is neutral below 80 %; at 80 % and up it is attention
// with the icon and the words "Near cap"; at 100 % and up it is danger with
// "Over cap". The fill is clamped to the track, the numbers are not.
import type { ReactNode } from "react";
import { NamedIcon } from "../icons";
import { TONE_ICON } from "./tone";

export const NEAR_CAP = 0.8;

export type SpendState = "none" | "ok" | "near" | "over";

export function spendState(used: number, cap: number | null | undefined): SpendState {
  if (typeof cap !== "number" || !Number.isFinite(cap) || cap <= 0) return "none";
  if (!Number.isFinite(used) || used < 0) return "ok";
  if (used >= cap) return "over";
  return used >= cap * NEAR_CAP ? "near" : "ok";
}

const WORD: Record<SpendState, string> = { none: "no cap", ok: "", near: "Near cap", over: "Over cap" };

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
  const pct = capped && Number.isFinite(used) ? Math.max(0, Math.min(100, Math.round((used / (cap as number)) * 100))) : 0;
  const tone = state === "over" ? "danger" : state === "near" ? "attention" : null;
  const value = capped ? `${format(used)} of ${format(cap as number)}` : `${format(used)} · no cap`;
  const text = WORD[state] && capped ? `${value}, ${WORD[state].toLowerCase()}` : value;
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
      {capped && (
        <div
          className="ui-spend-track"
          role="meter"
          aria-label={label}
          aria-valuemin={0}
          aria-valuemax={cap as number}
          aria-valuenow={used}
          aria-valuetext={text}
        >
          <div className="ui-spend-fill" style={{ width: `${pct}%` }} />
        </div>
      )}
      {missing && <p className="ui-spend-missing">{missing}</p>}
    </div>
  );
}

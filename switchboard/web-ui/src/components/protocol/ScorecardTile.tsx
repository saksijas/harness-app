// 054 Task 6 (spec 2026-11-03-054 §1): Home's Scorecard, beside the Gate.
// Today's numbers from Core (UTC): the gate k/n, merged PRs, fix rounds per
// delivery, findings, restacks and conflicts, stops by reason, interrupts,
// tokens per merged PR and time to merge. Shown only while crew is on (the
// numbers go to crew each night); a failed read shows nothing.
import { useScorecard } from "../../api/protocol";

const dash = "–";

function counts(d: Record<string, number>): string {
  const rows = Object.entries(d).sort(([a], [b]) => a.localeCompare(b));
  return rows.length ? rows.map(([k, v]) => `${k} ${v}`).join(", ") : "none";
}

export function ScorecardTile() {
  const card = useScorecard();
  const s = card.data;
  if (!s || !s.enabled) return null;
  const rows: [string, string][] = [
    ["Gate", `${s.gate_passed}/${s.gate_total}`],
    ["Merged PRs", String(s.merged)],
    ["Fix rounds per delivery", s.fix_rounds == null ? dash : String(s.fix_rounds)],
    ["Findings", counts(s.findings)],
    ["Restacks, conflicts", `${s.restacks}, ${s.conflicts}`],
    ["Stops", counts(s.stops)],
    ["Interrupts", String(s.interrupts)],
    ["Tokens per merged PR", s.tokens_per_merged_pr == null ? dash : s.tokens_per_merged_pr.toLocaleString("en")],
    ["Time to merge", s.time_to_merge_min == null ? dash : `${Math.round(s.time_to_merge_min)} min`],
  ];
  return (
    <section aria-label="Scorecard" className="home-section scorecard-tile">
      <div className="home-section-head">
        <h2>Scorecard</h2>
        <span className="muted">{s.day} UTC</span>
      </div>
      <div className="scorecard-body">
        <dl className="scorecard-rows">
          {rows.map(([k, v]) => (
            <div key={k}>
              <dt>{k}</dt>
              <dd>{v}</dd>
            </div>
          ))}
        </dl>
        <p className="muted small">
          {s.reported_day === s.day
            ? "Sent to crew tonight."
            : s.reported_day
              ? `Last sent to crew for ${s.reported_day}.`
              : "Sent to crew each night at 22:30 UTC."}
        </p>
      </div>
    </section>
  );
}

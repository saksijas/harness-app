// Review-outcome learning Task 3 (spec 2026-11-04-review-outcome-learning
// D8): Home's Review learning card. This week's findings, the false-positive
// and miss rate per reviewer runtime, the top withdrawn and top late pattern,
// and the command for the full brief. Hidden while the week has nothing (or
// the read failed). It changes nothing: instruction changes come only as crew
// rule proposals the operator approves.
import { pct, useReviewLearning } from "../api/reviewLearning";

export function ReviewLearningCard() {
  const q = useReviewLearning();
  const b = q.data;
  if (!b || (b.counts.total ?? 0) === 0) return null;
  const topWithdrawn = b.withdrawn[0];
  const topLate = b.late[0];
  return (
    <section aria-label="Review learning" className="home-section">
      <div className="home-section-head">
        <h2>Review learning</h2>
        <span className="small muted">{b.week}</span>
      </div>
      <dl className="scorecard-rows">
        <div>
          <dt>Findings</dt>
          <dd>
            {b.counts.total} · {b.counts.fixed ?? 0} fixed, {b.counts.withdrawn ?? 0} withdrawn, {b.counts.late ?? 0}{" "}
            late
          </dd>
        </div>
        {Object.entries(b.runtimes).map(([rt, m]) => (
          <div key={rt}>
            <dt>{rt}</dt>
            <dd>
              {pct(m.fp_rate)} false positives · {pct(m.miss_rate)} missed
            </dd>
          </div>
        ))}
        {topWithdrawn && (
          <div>
            <dt>Top withdrawn</dt>
            <dd>
              {topWithdrawn.pattern} ({topWithdrawn.count})
            </dd>
          </div>
        )}
        {topLate && (
          <div>
            <dt>Top late</dt>
            <dd>
              {topLate.pattern} ({topLate.count})
            </dd>
          </div>
        )}
      </dl>
      <p className="small muted">
        Full brief: <code>switchboard review learn</code>. {b.note}
      </p>
    </section>
  );
}

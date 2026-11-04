// 034 Task 6 (spec 2026-11-03-034 UI): Home's Gate section. "Gate k/n" (or
// "Gate passed"), today's interrupts against the target of 5, the last 7
// days (a day over the target is marked), and a link to the Gate tab. Not
// shown when the gate cannot be read: Home stays as it was.
import { Link } from "react-router";
import { useGate } from "../../api/gate";

export function GateTile() {
  const gate = useGate();
  const g = gate.data;
  if (!g) return null;
  const n = g.interrupts;
  const over = n.today > n.target;
  return (
    <section aria-label="Gate" className="home-section gate-tile">
      <div className="home-section-head">
        <h2>Gate</h2>
        <Link className="home-more" to="/?view=gate">
          Open the gate
        </Link>
      </div>
      <div className="gate-tile-body">
        <p className="gate-score" data-passes={g.passes || undefined}>
          {g.passes ? "Gate passed" : `Gate ${g.passed}/${g.total}`}
        </p>
        <p className="gate-interrupts" data-over={over || undefined}>
          Interrupts today <strong className="home-count">{n.today}</strong>{" "}
          <span className="muted">(target ≤ {n.target})</span>
        </p>
        <ol className="gate-week" aria-label="Interrupts, last 7 days">
          {n.days.map((d) => (
            <li key={d.day} data-over={d.count > n.target || undefined} title={d.day}>
              <span className="sr-only">{d.day}: </span>
              {d.count}
            </li>
          ))}
        </ol>
      </div>
    </section>
  );
}

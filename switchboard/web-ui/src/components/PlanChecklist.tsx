// repolish Task 11: the run's plan (the agent's latest todo list) as a checklist.
import type { components } from "../api/schema";

type PlanItem = components["schemas"]["PlanItemOut"];

const MARK: Record<PlanItem["state"], [string, string]> = {
  done: ["✓", "done"],
  active: ["●", "in progress"],
  pending: ["○", "to do"],
};

/** k = the first active item + 1; with none active, the item after the last
 * done one (capped at n, so a finished plan reads "Step n of n"). */
export function planStep(items: PlanItem[]): number {
  const active = items.findIndex((i) => i.state === "active");
  if (active >= 0) return active + 1;
  const done = items.filter((i) => i.state === "done").length;
  return Math.min(done + 1, items.length);
}

export function PlanChecklist({ items }: { items: PlanItem[] }) {
  return (
    <section className="plan-checklist" aria-labelledby="plan-h">
      <h2 id="plan-h" className="sr-only">
        Plan
      </h2>
      <ol aria-label="Plan">
        {items.map((item, i) => {
          const [glyph, label] = MARK[item.state] ?? MARK.pending;
          return (
            <li key={i} className={`plan-item plan-${item.state}`}>
              <span role="img" aria-label={label} className="plan-mark">
                {glyph}
              </span>
              {item.text}
            </li>
          );
        })}
      </ol>
      <p className="muted small">
        Step {planStep(items)} of {items.length}
      </p>
    </section>
  );
}
// end repolish Task 11

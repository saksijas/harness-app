// stacked PRs Task 5: a composed task's PRs in stack order (bottom first),
// each with its link, head → base, a draft mark and its watch's state. Read
// from the task detail's `pr_stack`; nothing here can be edited.
import type { components } from "../api/schema";

type StackRow = components["schemas"]["PrStackRowOut"];

export function PrStackPanel({ stack }: { stack: StackRow[] | null | undefined }) {
  if (!stack || stack.length === 0) return null;
  const rows = [...stack].sort((a, b) => a.position - b.position);
  return (
    <section className="card pr-stack" aria-label="Pull requests">
      <h2>Pull requests</h2>
      <ol className="pr-stack-list">
        {rows.map((p) => (
          <li key={p.position}>
            <a href={p.url} target="_blank" rel="noreferrer">
              {p.number != null ? `#${p.number}` : p.url}
            </a>{" "}
            <code>
              {p.head} → {p.base}
            </code>
            {p.draft && <span className="muted small"> · draft</span>}
            <span className="muted small"> · {p.watch_state ?? "not watched"}</span>
          </li>
        ))}
      </ol>
    </section>
  );
}

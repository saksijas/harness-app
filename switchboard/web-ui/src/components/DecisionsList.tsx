// Pair Task 24: Chat's Decisions tab. What the orchestrator did on its own,
// newest first: the tasks it made and the questions it handed to you. Every
// string comes from the server's cleaned text and is shown as a text node.
import { Link } from "react-router";
import { useDecisions } from "../api/queries";
import type { DecisionRow } from "../api/types";
import { ageText } from "../lib/cards";
import { EmptyState } from "./EmptyState";
import { ErrorNotice } from "./Notice";
import { ListSkeleton } from "./Skeleton";

const KIND: Record<DecisionRow["kind"], string> = { task_created: "Created", escalation: "Escalated" };

export function DecisionRows({ rows, now = Date.now() }: { rows: DecisionRow[]; now?: number }) {
  return (
    <ul className="decisions" aria-label="Decisions">
      {rows.map((r) => {
        const seconds = Math.max(0, Math.floor((now - Date.parse(r.at)) / 1000));
        return (
          <li key={r.id} className="decision-row" data-kind={r.kind}>
            <span className="chip decision-chip">{KIND[r.kind]}</span>
            <span className="decision-text">{r.text}</span>
            {r.href && (
              <Link className="decision-link" to={r.href}>
                Open task
              </Link>
            )}
            <time className="muted small" dateTime={r.at}>
              {Number.isNaN(seconds) ? "" : ageText(seconds)}
            </time>
          </li>
        );
      })}
    </ul>
  );
}

export function DecisionsList() {
  const q = useDecisions();
  const rows = q.data?.pages.flatMap((p) => p.rows) ?? [];
  if (q.isError) return <ErrorNotice error={q.error} onRetry={() => void q.refetch()} />;
  if (!q.data) return <ListSkeleton rows={3} label="Loading decisions" />;
  if (rows.length === 0) {
    return (
      <EmptyState
        title="No decisions yet"
        body="Tasks the orchestrator creates and questions it hands to you will be listed here."
      />
    );
  }
  return (
    <section className="decisions-wrap" aria-label="Decisions list">
      <DecisionRows rows={rows} />
      {q.hasNextPage && (
        <button type="button" disabled={q.isFetchingNextPage} onClick={() => void q.fetchNextPage()}>
          Show older
        </button>
      )}
    </section>
  );
}

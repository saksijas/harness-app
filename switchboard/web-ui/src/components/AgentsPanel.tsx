import { Link } from "react-router";
import type { ActiveRun } from "../api/types";
import { ago } from "../lib/format";
import { STATE_LABEL, agentState, runActivity } from "../lib/plainActivity";
import "../agents-panel.css";

/** The agents list (agents-panel). `runs` arrives already filtered and
 * ordered (`sortAgents`) so the owner's j/k/Enter keys match what is shown.
 *
 * Every string from an agent (title, role, account, activity) is a React
 * text child: no Markdown, no HTML, no `title=` tooltips. The activity line
 * is `plainActivity`, never a command, pattern or tool summary. */
export function AgentsPanel({
  runs,
  selected,
  onReview,
  reviewLabel = "Review and approve",
}: {
  runs: ActiveRun[];
  selected: number;
  /** Chat page: called first with the question id; true means handled. */
  onReview?: (questionId: string) => boolean;
  reviewLabel?: string;
}) {
  if (runs.length === 0) return <p className="muted">No agents running.</p>;
  return (
    <ul className="runs agents">
      {runs.map((run, i) => {
        const state = agentState(run);
        const name = run.title || run.id;
        const classes = [
          i === selected ? "selected" : "",
          state === "waiting on you" ? "needs-you" : "",
        ]
          .filter(Boolean)
          .join(" ");
        return (
          <li key={run.id} className={classes || undefined}>
            <div className="row">
              <Link to={`/runs/${run.id}`}>{name}</Link>
              <span className={`badge agent-state state-${state.replace(/ /g, "-")}`}>
                {STATE_LABEL[state]}
              </span>
            </div>
            <div className="agent-activity" aria-label={`Latest activity of ${name}`}>
              {runActivity(run)}
            </div>
            <div className="muted small agent-meta">
              <span>
                {run.role} · {run.account ?? run.runtime} · {ago(run.last_activity_at)}
              </span>
              <Link to={`/tasks/${run.task_id}`}>Task</Link>
            </div>
            {run.pending_question_id && (
              <Link
                className="button review"
                to={`/questions/${run.pending_question_id}`}
                onClick={(event) => {
                  if (onReview?.(run.pending_question_id!)) event.preventDefault();
                }}
              >
                {reviewLabel}
              </Link>
            )}
          </li>
        );
      })}
    </ul>
  );
}

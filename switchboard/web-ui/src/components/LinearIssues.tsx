import { useState } from "react";
import { Link, useNavigate } from "react-router";
import { ApiError } from "../api/client";
import { LINEAR_NEEDS_YOU, useLinearIssues, useStartLinearIssue } from "../api/queries";
import type { CreatedTask, LinearIssue } from "../api/types";
import { LinearIssueLink } from "./LinearBadge";
import { ErrorNotice } from "./Notice";

/** What a row that cannot be started is waiting for. */
const WAITING: Record<string, string> = {
  unroutable: "maps to no repository",
  refused: "was refused",
  waiting_slot: "waits for a free slot",
};

/** The Linear rows that wait on the operator (one query, shared with the
 * inbox's empty line). Linear off answers 409: no rows. */
export function useLinearNeedsYou(): LinearIssue[] {
  return useLinearIssues(LINEAR_NEEDS_YOU).data ?? [];
}

function IssueItem({ issue }: { issue: LinearIssue }) {
  const navigate = useNavigate();
  const start = useStartLinearIssue();
  const [refused, setRefused] = useState<CreatedTask | null>(null);
  const confirm = issue.intake === "needs_confirmation";
  const where = [issue.team_key, issue.project_name, issue.repo && `→ ${issue.repo}`]
    .filter(Boolean)
    .join(" · ");
  const conflict = start.error instanceof ApiError && start.error.status === 409;
  return (
    <li>
      <div>
        <LinearIssueLink identifier={issue.identifier} url={issue.url} />{" "}
        {confirm ? issue.reason : (WAITING[issue.intake] ?? issue.intake)}
      </div>
      <div className="linear-title">{issue.title}</div>
      <div className="muted small">{where}</div>
      {!confirm && issue.reason && <div className="small">{issue.reason}</div>}
      {issue.fix && <div className="muted small fix">fix: {issue.fix}</div>}
      {confirm && (
        <button
          type="button"
          className="primary"
          aria-label={`Start ${issue.identifier}`}
          disabled={start.isPending || start.isSuccess}
          onClick={() =>
            start.mutate(issue.issue_id, {
              onSuccess: (task) => {
                // Created, but its start was refused: say so (creating it
                // again would duplicate it).
                if (task.refused) setRefused(task);
                else void navigate(`/tasks/${task.id}`);
              },
            })
          }
        >
          Start
        </button>
      )}
      {start.error && (
        <ErrorNotice error={start.error} prefix={conflict ? "Not started: " : undefined} />
      )}
      {refused?.refused && (
        <p role="alert">
          Created, but not started: {refused.refused.error}.{" "}
          <Link to={`/tasks/${refused.id}`}>Open the task</Link> to start it again.
        </p>
      )}
    </li>
  );
}

/** M4L Task 12: Linear issues in the inbox's "Needs you": issues labelled
 * by someone else (or with unknown label provenance) wait for Start; issues
 * that cannot start show their reason and fix. Everything from Linear
 * (titles, reasons, project names) is React text; links come only from the
 * API's linear.app url. Nothing renders while Linear is off or nothing
 * waits. */
export function LinearIssues({ filter }: { filter: "needs_you" }) {
  const issues = useLinearIssues(filter === "needs_you" ? LINEAR_NEEDS_YOU : []);
  const rows = issues.data ?? [];
  if (rows.length === 0) return null;
  return (
    <section className="linear-issues" aria-labelledby="linear-needs-heading">
      <h4 id="linear-needs-heading">From Linear</h4>
      <ul>
        {rows.map((issue) => (
          <IssueItem key={issue.issue_id} issue={issue} />
        ))}
      </ul>
    </section>
  );
}

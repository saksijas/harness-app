import { useState } from "react";
import { Link, useNavigate } from "react-router";
import { ApiError } from "../api/client";
import { GH_NEEDS_YOU, useGitHubIssues, useStartGitHubIssue } from "../api/queries";
import type { CreatedTask, GitHubIssue } from "../api/types";
import { GitHubIssueLink } from "./GitHubIssueBadge";
import { ErrorNotice } from "./Notice";

/** What a row that cannot be started is waiting for. */
const WAITING: Record<string, string> = {
  refused: "was refused",
  waiting_slot: "waits for a free slot",
};

/** The GitHub rows that wait on the operator (one query, shared with Home's
 * empty line). Intake off answers 409: no rows. */
export function useGitHubNeedsYou(): GitHubIssue[] {
  return useGitHubIssues(GH_NEEDS_YOU).data ?? [];
}

function IssueItem({ issue }: { issue: GitHubIssue }) {
  const navigate = useNavigate();
  const start = useStartGitHubIssue();
  const [refused, setRefused] = useState<CreatedTask | null>(null);
  const confirm = issue.intake === "needs_confirmation";
  const conflict = start.error instanceof ApiError && start.error.status === 409;
  return (
    <li>
      <div>
        <GitHubIssueLink reference={issue.ref} url={issue.url} />{" "}
        {confirm ? issue.reason : (WAITING[issue.intake] ?? issue.intake)}
      </div>
      <div className="github-title">{issue.title}</div>
      {!confirm && issue.reason && <div className="small">{issue.reason}</div>}
      {issue.fix && <div className="muted small fix">fix: {issue.fix}</div>}
      {confirm && (
        <button
          type="button"
          className="primary"
          aria-label={`Start ${issue.ref}`}
          disabled={start.isPending || start.isSuccess}
          onClick={() =>
            start.mutate(issue.node_id, {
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

/** P2b Task 10: GitHub issues in Home's "Needs you": issues labelled by someone
 * else (or with unknown label provenance) wait for Start; issues that cannot
 * start show their reason and fix. Everything from GitHub is React text; links
 * come only from the API's github.com url. Nothing renders while the intake is
 * off or nothing waits. */
export function GitHubIssues({ filter }: { filter: "needs_you" }) {
  const issues = useGitHubIssues(filter === "needs_you" ? GH_NEEDS_YOU : []);
  const rows = issues.data ?? [];
  if (rows.length === 0) return null;
  return (
    <section className="github-issues" aria-labelledby="github-needs-heading">
      <h4 id="github-needs-heading">From GitHub</h4>
      <ul>
        {rows.map((issue) => (
          <IssueItem key={issue.node_id} issue={issue} />
        ))}
      </ul>
    </section>
  );
}

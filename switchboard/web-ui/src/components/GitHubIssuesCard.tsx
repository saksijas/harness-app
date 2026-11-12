import { githubIssuesOn, useGitHubIssuesStatus, usePollGitHubIssues } from "../api/queries";
import { fullStamp, relativeTime } from "../lib/chatTime";
import { ErrorNotice, Notice } from "./Notice";

const at = (iso: string) => iso.slice(0, 16).replace("T", " ");

/** P2b Task 10: Settings -> Connections -> GitHub issues. On or off, the
 * operator whose label starts a task, the repos, slots, the last poll, backoff
 * and errors, the server's check lines, the fix and Poll now. The token never
 * reaches the browser (gh keeps it, the API serves none of it); login is
 * CLI-only, so a fix is text to copy, never a form. Only named fields are
 * shown, all as React text (errors and check lines come from GitHub and gh). */
export function GitHubIssuesCard() {
  const status = useGitHubIssuesStatus();
  const poll = usePollGitHubIssues();
  const s = status.data;
  const on = githubIssuesOn(s);
  return (
    <section aria-labelledby="github-issues-heading" className="card github-card">
      <h2 id="github-issues-heading">GitHub issues</h2>
      {status.isError && (
        <ErrorNotice
          tone="info"
          error={status.error}
          prefix="GitHub issues status could not be read: "
        />
      )}
      {!status.isError && s && !on && (
        <>
          <p>GitHub issues aren't turned on. Turn them on to start tasks from labelled issues.</p>
          {(s.fix || s.problem) && (
            <details className="manual">
              <summary>Set up manually</summary>
              {s.problem && <p className="muted small">{s.problem}</p>}
              {s.fix && <p className="small">{s.fix}</p>}
            </details>
          )}
        </>
      )}
      {!status.isError && s && on && (
        <>
          <p>
            Operator {s.operator_login ?? "(not resolved yet)"}
            {s.repos.length > 0 && ` · ${s.repos.join(", ")}`}
          </p>
          {s.paused && (
            <Notice tone="warning" title="GitHub rejected the gh login">
              Polling is paused. {s.fix}
            </Notice>
          )}
          {s.lines.length > 0 && (
            <ul className="small github-lines" aria-label="GitHub checks">
              {s.lines.map((line, i) => (
                <li key={i}>
                  {line.name}: {line.detail}
                  {line.level !== "ok" && ` (${line.level})`}
                </li>
              ))}
            </ul>
          )}
          <dl className="facts">
            <div>
              <dt>Last poll</dt>
              <dd>
                {s.last_poll_at ? (
                  <span title={fullStamp(s.last_poll_at)}>{relativeTime(s.last_poll_at)}</span>
                ) : (
                  "not yet"
                )}
              </dd>
            </div>
            <div>
              <dt>Deliveries</dt>
              <dd>
                {s.open} of {s.max_open} GitHub deliveries open
                {s.waiting > 0 &&
                  ` · ${s.waiting} ${s.waiting === 1 ? "issue waits" : "issues wait"} for a free slot`}
                {s.needs_confirmation > 0 && ` · ${s.needs_confirmation} wait for your Start`}
              </dd>
            </div>
          </dl>
          {s.next_poll_at && <p className="muted small">Next poll {at(s.next_poll_at)} (UTC)</p>}
          {s.last_error && <p className="warn small github-error">Last error: {s.last_error}</p>}
          {Object.entries(s.repo_errors).map(([repo, error]) => (
            <p key={repo} className="warn small github-error">
              {repo}: {error}
            </p>
          ))}
          {s.backoff_until && (
            <p className="muted small">Backing off until {at(s.backoff_until)} (UTC)</p>
          )}
          <p className="muted small">
            Repositories take issues when <code>github_issues: true</code> is set on them in
            repos.yaml.
          </p>
          {!s.paused && (
            <button type="button" disabled={poll.isPending} onClick={() => poll.mutate()}>
              Poll now
            </button>
          )}
          {poll.error && <ErrorNotice error={poll.error} />}
        </>
      )}
    </section>
  );
}

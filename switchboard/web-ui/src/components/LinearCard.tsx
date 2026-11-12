import { linearOn, useLinearStatus, usePollLinear, useRepos } from "../api/queries";
import { fullStamp, relativeTime } from "../lib/chatTime"; // repolish Task 7
import { ErrorNotice } from "./Notice";

const at = (iso: string) => iso.slice(0, 16).replace("T", " ");

function Command({ text }: { text: string }) {
  return (
    <pre className="command">
      <code>{text}</code>
    </pre>
  );
}

// Settings cards fit: the server's off fix is "<command>, then <step>";
// the code block holds the command alone (with `--config <dir>`, so a copied
// line runs as written), the step follows as plain text.
const LOGIN = /^(?:.*\s)?switchboard linear login$/;

function splitFix(fix: string): { command: string; then: string | null } {
  const cut = fix.indexOf(", then ");
  if (cut < 0) return { command: fix, then: null };
  let command = fix.slice(0, cut).trim();
  if (LOGIN.test(command)) command = `${command} --config <dir>`;
  const rest = fix.slice(cut + 2).trim();
  return { command, then: /[.!?]$/.test(rest) ? rest : `${rest}.` };
}

function Fix({ text }: { text: string }) {
  const { command, then } = splitFix(text);
  return (
    <>
      <Command text={command} />
      {then && <p className="muted small">{then}</p>}
    </>
  );
}
// end Settings cards fit

/** M4L final fixes (8): which repository takes which team's (and
 * project's) issues, from GET /api/repos; plain text. */
function Mapping() {
  const repos = useRepos();
  const mapped = (repos.data ?? []).filter((r) => r.linear_team);
  if (!repos.isSuccess) return null;
  if (mapped.length === 0) {
    return (
      <p className="muted small">
        No repository takes Linear issues yet: set <code>linear_team</code> (and optionally{" "}
        <code>linear_project</code>) on a repo in repos.yaml.
      </p>
    );
  }
  return (
    <table className="linear-mapping small" aria-label="Repositories and Linear teams">
      <thead>
        <tr>
          <th scope="col">Repository</th>
          <th scope="col">Team</th>
          <th scope="col">Project</th>
        </tr>
      </thead>
      <tbody>
        {mapped.map((r) => (
          <tr key={r.alias}>
            <td>{r.alias}</td>
            <td>{r.linear_team}</td>
            <td>{r.linear_project ?? "any"}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** M4L Task 12: Settings → Linear. On or off, whom the key signs in as, the
 * last poll, backoff and errors, the fix line and Poll now. The key never
 * reaches the browser (the API serves none of it); login is CLI-only, so
 * the fix is a command to copy, never a form. Only named fields are shown,
 * and all of them as React text (workspace names and errors come from
 * Linear). M4L final fixes: the repo -> team mapping table (8), the issues
 * waiting for a free slot (17) and the next poll (18). */
export function LinearCard() {
  const status = useLinearStatus();
  const poll = usePollLinear();
  const s = status.data;
  const on = linearOn(s);
  return (
    <section aria-labelledby="linear-heading" className="card linear-card">
      <h2 id="linear-heading">Linear</h2>
      {/* repolish Task 22 */}
      {status.isError && (
        <ErrorNotice tone="info" error={status.error} prefix="Linear status could not be read: " />
      )}
      {!status.isError && s && !on && (
        <>
          <p>Linear isn't connected. Connect it to start tasks from issues.</p>
          {(s.fix || s.problem) && (
            <details className="manual">
              <summary>Set up manually</summary>
              {s.problem && <p className="muted small">{s.problem}</p>}
              {s.fix && (
                <>
                  <p className="muted small">Run this in a terminal on the host:</p>
                  <Fix text={s.fix} />
                </>
              )}
            </details>
          )}
        </>
      )}
      {/* end repolish Task 22 */}
      {!status.isError && s && on && (
        <>
          <p>
            {s.signed_in
              ? `Connected as ${s.viewer ?? "(unknown)"}${s.workspace ? ` (${s.workspace})` : ""}`
              : "Linear isn't connected. Connect it to start tasks from issues."}
          </p>
          {!s.signed_in && s.problem && <p className="warn small">{s.problem}</p>}
          {/* repolish Task 22: the command is never primary text */}
          {!s.signed_in && s.fix && (
            <details className="manual">
              <summary>Set up manually</summary>
              <p className="muted small">Run this in a terminal on the host:</p>
              <Fix text={s.fix} />
            </details>
          )}
          {/* end repolish Task 22 */}
          <dl className="facts">
            <div>
              <dt>Last poll</dt>
              <dd>{s.last_poll_at ? <span title={fullStamp(s.last_poll_at)}>{relativeTime(s.last_poll_at)}</span> : "not yet"}</dd>
            </div>
            <div>
              <dt>Deliveries</dt>
              <dd>
                {s.open} of {s.max_open} Linear deliveries open
                {s.waiting > 0 &&
                  ` · ${s.waiting} ${s.waiting === 1 ? "issue waits" : "issues wait"} for a free slot`}
              </dd>
            </div>
          </dl>
          {s.next_poll_at && (
            <p className="muted small">Next poll {at(s.next_poll_at)} (UTC)</p>
          )}
          {s.last_error && <p className="warn small linear-error">Last error: {s.last_error}</p>}
          {s.backoff_until && (
            <p className="muted small">Backing off until {at(s.backoff_until)} (UTC)</p>
          )}
          {s.truncated && (
            <p className="muted small">
              The last poll did not see every issue; the next poll goes on from there.
            </p>
          )}
          {s.skipped.length > 0 && (
            <ul className="small linear-skipped" aria-label="Issues the last poll skipped">
              {s.skipped.map((line, i) => (
                <li key={i}>{line}</li>
              ))}
            </ul>
          )}
          <p className="muted small">
            Repositories take issues from the Linear team (and project) named by{" "}
            <code>linear_team</code> and <code>linear_project</code> in repos.yaml.
          </p>
          <Mapping />
          <button type="button" disabled={poll.isPending} onClick={() => poll.mutate()}>
            Poll now
          </button>
          {poll.error && <ErrorNotice error={poll.error} />}
        </>
      )}
    </section>
  );
}

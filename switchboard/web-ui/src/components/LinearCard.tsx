import { linearOn, useLinearStatus, usePollLinear } from "../api/queries";
import { ago } from "../lib/format";

const at = (iso: string) => iso.slice(0, 16).replace("T", " ");

function Command({ text }: { text: string }) {
  return (
    <pre className="command">
      <code>{text}</code>
    </pre>
  );
}

/** M4L Task 12: Settings → Linear. On or off, whom the key signs in as, the
 * last poll, backoff and errors, the fix line and Poll now. The key never
 * reaches the browser (the API serves none of it); login is CLI-only, so
 * the fix is a command to copy, never a form. Only named fields are shown,
 * and all of them as React text (workspace names and errors come from
 * Linear). The repo mapping lives in repos.yaml; the API does not serve it
 * yet, so the card points there. */
export function LinearCard() {
  const status = useLinearStatus();
  const poll = usePollLinear();
  const s = status.data;
  const on = linearOn(s);
  return (
    <section aria-labelledby="linear-heading" className="linear-card">
      <h2 id="linear-heading">Linear</h2>
      {status.isError && (
        <p className="muted small">Linear status could not be read: {status.error.message}</p>
      )}
      {s && !on && (
        <>
          <p>{s.problem ?? "Linear is off"}</p>
          {s.fix && (
            <>
              <p className="muted small">Run this in a terminal on the host:</p>
              <Command text={s.fix} />
            </>
          )}
        </>
      )}
      {s && on && (
        <>
          <p>
            {s.signed_in
              ? `Linear: signed in as ${s.viewer ?? "(unknown)"}${s.workspace ? ` (${s.workspace})` : ""}`
              : "Linear: not signed in"}
          </p>
          {!s.signed_in && s.problem && <p className="warn small">{s.problem}</p>}
          {!s.signed_in && s.fix && <Command text={s.fix} />}
          <dl className="facts">
            <div>
              <dt>Last poll</dt>
              <dd>{s.last_poll_at ? ago(s.last_poll_at) : "not yet"}</dd>
            </div>
            <div>
              <dt>Deliveries</dt>
              <dd>
                {s.open} of {s.max_open} Linear deliveries open
              </dd>
            </div>
          </dl>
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
          <button type="button" disabled={poll.isPending} onClick={() => poll.mutate()}>
            Poll now
          </button>
          {poll.error && <p role="alert">{poll.error.message}</p>}
        </>
      )}
    </section>
  );
}

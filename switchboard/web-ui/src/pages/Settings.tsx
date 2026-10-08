import { useState } from "react";
import { Link } from "react-router"; // repolish Task 5
import { NamedIcon } from "../components/icons"; // repolish Task 5
import { useAccountChecks, useCheckAccount, useMe, useRepos } from "../api/queries";
import type { Account, Repo } from "../api/types";
import { AddRepo } from "../components/AddRepo";
import { GithubLogin } from "../components/GithubLogin"; // M3c github login
import { ExecutorSettings } from "../components/ExecutorSettings"; // M5 Task 11
import { LinearCard } from "../components/LinearCard"; // M4L Task 12
import { PermissionGrants } from "../components/PermissionGrants"; // yolo mode

/** M2b label, for an account payload from before M3c (no `status`).
 * Cooldowns are stored, not cleared: one that has passed means ready. */
function accountState(a: Account, now: Date): string {
  if (!a.usable) return "needs re-login";
  if (a.cooldown_until) {
    const until = new Date(a.cooldown_until);
    if (until > now) {
      const time = until.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
      return `cooling down until ${time}`;
    }
  }
  return "ready";
}

/** Said when a cooling account's fix comes without the server's warning. */
const COOLING_WARNING = "not needed: the account comes back by itself when the cooldown ends";

function usageText(a: Account): string {
  const usage = a.usage ?? [];
  if (usage.length === 0) return "-";
  return usage
    .map((u) => `${u.kind} ${u.used_percent === null ? "?" : `${u.used_percent}%`}`)
    .join(", ");
}

/** Settings cards fit: copies the fix command alone (never its label).
 * Shown only where the browser offers a clipboard. */
function CopyFix({ alias, text }: { alias: string; text: string }) {
  const [copied, setCopied] = useState(false);
  const clipboard = typeof navigator !== "undefined" ? navigator.clipboard : undefined;
  if (!clipboard) return null;
  return (
    <button
      type="button"
      className="nowrap"
      aria-label={`Copy the fix for ${alias}`}
      onClick={() =>
        void clipboard.writeText(text).then(
          () => setCopied(true),
          () => setCopied(false),
        )
      }
    >
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

/** The fix line: nothing for a ready account; a fix that is only an override
 * (a cooldown ends by itself) is labelled so, with its warning.
 * Settings cards fit: its own full-width row under the account's row (one
 * cell spanning every column), the command as code with a copy button. */
function FixRow({ a, columns }: { a: Account; columns: number }) {
  if (!a.fix || !a.status || a.status === "ready") return null;
  const warning = a.fix_warning || (a.status.startsWith("cooling") ? COOLING_WARNING : null);
  return (
    <tr role="row" className="fix-row">
      <td role="cell" colSpan={columns} data-label="Fix">
        {warning && <div className="warn small">{warning}</div>}
        <div className="fix-line small">
          <span className="muted">{warning ? "override:" : "fix:"}</span>{" "}
          <code className="fix-command">{a.fix}</code> <CopyFix alias={a.alias} text={a.fix} />
        </div>
      </td>
    </tr>
  );
}

// M4 Task 19
/** A repo's delivery settings from repos.yaml, read-only (they change in
 * the file, not here). Older payloads carry none of the fields. */
function RepoDelivery({ repo }: { repo: Repo }) {
  const commands = repo.validation ?? null;
  const id = `repo-delivery-${repo.alias}`;
  return (
    <section className="repo-delivery" aria-labelledby={id}>
      <h3 id={id}>Delivery settings: {repo.alias}</h3>
      <dl className="facts">
        <div>
          <dt>GitHub</dt>
          <dd>{repo.github ?? "not set"}</dd>
        </div>
        <div>
          <dt>Pull requests</dt>
          <dd>{repo.publish_draft ? "draft PRs" : "ready for review"}</dd>
        </div>
        <div>
          <dt>Review checklist</dt>
          <dd>{repo.checklist ?? "none"}</dd>
        </div>
        {repo.macos_network && (
          <div>
            <dt>macOS network</dt>
            <dd>allowed for validation</dd>
          </div>
        )}
      </dl>
      {commands === null ? (
        <p className="muted small">
          No validation commands: deliveries are refused until repos.yaml has a validation block.
        </p>
      ) : (
        <ul className="small commands" aria-label="Validation commands">
          {commands.map((c) => (
            <li key={c.name}>
              <strong>{c.name}</strong> <code>{c.run.join(" ")}</code>
              <span className="muted">
                {" · "}
                {c.required ? "required" : "optional"}
                {c.network && " · network"}
                {c.cwd && c.cwd !== "." && ` · in ${c.cwd}`}
                {` · ${c.timeout_seconds} s`}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
// end M4 Task 19

interface Props {
  /** The first wait before accounts are refetched while a check is still
   * running (it then backs off; see `CheckPoll`). */
  checkPollMs?: number;
}

/** Check now per account: which ones are waiting for an answer, and the last
 * error of each (one account's click never clears another's). */
function useChecks(restart: (alias: string) => void) {
  const check = useCheckAccount();
  const [pending, setPending] = useState<ReadonlySet<string>>(new Set());
  const [errors, setErrors] = useState<Readonly<Record<string, string>>>({});
  const run = (alias: string) => {
    if (pending.has(alias)) return;
    restart(alias);
    setPending((p) => new Set(p).add(alias));
    setErrors(({ [alias]: _, ...rest }) => rest);
    // mutateAsync settles once per call (mutate's own callbacks only fire
    // for the latest one).
    check
      .mutateAsync(alias)
      .catch((error: Error) => setErrors((e) => ({ ...e, [alias]: error.message })))
      .finally(() =>
        setPending((p) => {
          const next = new Set(p);
          next.delete(alias);
          return next;
        }),
      );
  };
  return { pending, errors, run };
}

/** Who is looking, run capacity and account health, repositories, this build.
 * Access is Tailscale only (no sign-in) and there is no Web Push. The only
 * actions are Check now (per account) and Add repo; enable, disable and
 * login stay CLI-only (they change what runs; login needs a terminal). Only
 * named fields are shown; nothing else the API might return (config paths,
 * fingerprints, ids) reaches the screen. */
export function Settings({ checkPollMs }: Props = {}) {
  const me = useMe();
  const { accounts, givenUp, restart } = useAccountChecks(
    checkPollMs === undefined ? {} : { baseMs: checkPollMs },
  );
  const repos = useRepos();
  const checks = useChecks(restart);
  const now = new Date();

  return (
    <div className="panes two settings">
      {/* repolish Task 5 */}
      <Link className="settings-row" to="/settings/agents">
        Agents &amp; personas <NamedIcon name="chevron" />
      </Link>
      {/* end repolish Task 5 */}
      <section aria-labelledby="access-heading">
        <h2 id="access-heading">Access</h2>
        {me.isError && <p role="alert">{me.error.message}</p>}
        {me.data && <p>Signed in through Tailscale as {me.data.email}</p>}
        {/* M3c github login */}
        <GithubLogin />
        {/* M4L Task 12 */}
        <LinearCard />
        {/* end M4L Task 12 */}
        <h2 id="repos-heading">Repositories</h2>
        {repos.isError && <p role="alert">{repos.error.message}</p>}
        {repos.data &&
          (repos.data.length === 0 ? (
            <p className="muted">No repositories configured.</p>
          ) : (
            <table aria-labelledby="repos-heading">
              <thead>
                <tr>
                  <th>Repository</th>
                  <th>Default branch</th>
                </tr>
              </thead>
              <tbody>
                {repos.data.map((r) => (
                  <tr key={r.alias}>
                    <td>{r.alias}</td>
                    <td>{r.default_branch}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ))}
        {/* M4 Task 19 */}
        {repos.data?.map((r) => <RepoDelivery key={r.alias} repo={r} />)}
        {/* end M4 Task 19 */}
        <AddRepo />
        {/* M5 Task 11 */}
        <ExecutorSettings />
        {/* end M5 Task 11 */}
        {/* yolo mode */}
        <PermissionGrants />
        {/* end yolo mode */}
        <h2>App</h2>
        <p className="muted small">Switchboard {__APP_VERSION__}</p>
      </section>
      <section aria-labelledby="capacity-heading">
        <h2 id="capacity-heading">Accounts</h2>
        {accounts.isError && <p role="alert">{accounts.error.message}</p>}
        {accounts.data && (
          <>
            <p className="muted">
              {accounts.data.active_runs} of {accounts.data.max_concurrent_runs} run slots in use
            </p>
            {accounts.data.accounts.length === 0 ? (
              <p className="muted">No accounts configured.</p>
            ) : (
              // Explicit roles: on a phone the rows are cards (display: block),
              // which drops the implicit table semantics.
              // Settings cards fit: a table wider than its card scrolls
              // inside it instead of widening the page.
              <div className="table-scroll">
                <table role="table" className="accounts" aria-labelledby="capacity-heading">
                  <thead role="rowgroup">
                    <tr role="row">
                      <th role="columnheader">Account</th>
                      <th role="columnheader">Provider</th>
                      <th role="columnheader">Runs</th>
                      <th role="columnheader">State</th>
                      <th role="columnheader">Usage</th>
                      <th role="columnheader">Health</th>
                    </tr>
                  </thead>
                  {(accounts.data.accounts as Account[]).map((a) => {
                    // A server-side check polled past its limit is given up:
                    // the row can be checked again.
                    const stale = a.checking === true && givenUp(a.alias);
                    const busy = checks.pending.has(a.alias) || (a.checking === true && !stale);
                    return (
                      // One row group per account: its row and its fix line.
                      <tbody role="rowgroup" className="account" key={a.alias}>
                        <tr role="row">
                          <td role="cell" data-label="Account">
                            <span className="nowrap">{a.alias}</span>
                          </td>
                          <td role="cell" data-label="Provider">
                            {a.provider}
                          </td>
                          <td role="cell" data-label="Runs">
                            {a.active_runs}/{a.max_runs}
                          </td>
                          <td role="cell" data-label="State">
                            <span>{a.status ? a.status : accountState(a, now)}</span>
                          </td>
                          <td role="cell" data-label="Usage">
                            {usageText(a)}
                          </td>
                          <td role="cell" data-label="Health">
                            {a.health_detail && (
                              <div className="muted small health-detail">{a.health_detail}</div>
                            )}
                            {busy && <div className="muted small">checking…</div>}
                            {stale && !busy && (
                              <div className="muted small">
                                still checking on the server; Check now to look again
                              </div>
                            )}
                            <button
                              type="button"
                              className="nowrap"
                              aria-label={`Check ${a.alias} now`}
                              disabled={busy}
                              onClick={() => checks.run(a.alias)}
                            >
                              Check now
                            </button>
                          </td>
                        </tr>
                        <FixRow a={a} columns={6} />
                      </tbody>
                    );
                  })}
                </table>
              </div>
            )}
            {Object.entries(checks.errors).map(([alias, message]) => (
              <p role="alert" key={alias}>
                {alias}: {message}
              </p>
            ))}
          </>
        )}
      </section>
    </div>
  );
}

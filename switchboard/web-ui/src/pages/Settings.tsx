import { useAccounts, useCheckAccount, useMe, useRepos } from "../api/queries";
import type { Account } from "../api/types";
import { AddRepo } from "../components/AddRepo";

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

/** The fix line: nothing for a ready account; a fix that is only an override
 * (a cooldown ends by itself) is labelled so, with its warning. */
function FixLine({ a }: { a: Account }) {
  if (!a.fix || !a.status || a.status === "ready") return null;
  const warning = a.fix_warning || (a.status.startsWith("cooling") ? COOLING_WARNING : null);
  if (warning) {
    return (
      <>
        <div className="warn small">{warning}</div>
        <div className="muted small fix">override: {a.fix}</div>
      </>
    );
  }
  return <div className="muted small fix">fix: {a.fix}</div>;
}

interface Props {
  /** How often accounts are refetched while a check is still running. */
  checkPollMs?: number;
}

/** Who is looking, run capacity and account health, repositories, this build.
 * Access is Tailscale only (no sign-in) and there is no Web Push. The only
 * actions are Check now (per account) and Add repo; enable, disable and
 * login stay CLI-only (they change what runs; login needs a terminal). Only
 * named fields are shown; nothing else the API might return (config paths,
 * fingerprints, ids) reaches the screen. */
export function Settings({ checkPollMs }: Props = {}) {
  const me = useMe();
  const accounts = useAccounts(checkPollMs);
  const repos = useRepos();
  const check = useCheckAccount();
  const now = new Date();
  const checkingHere = (alias: string) => check.isPending && check.variables === alias;

  return (
    <div className="panes two">
      <section aria-labelledby="access-heading">
        <h2 id="access-heading">Access</h2>
        {me.isError && <p role="alert">{me.error.message}</p>}
        {me.data && <p>Signed in through Tailscale as {me.data.email}</p>}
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
        <AddRepo />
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
              <table className="accounts" aria-labelledby="capacity-heading">
                <thead>
                  <tr>
                    <th>Account</th>
                    <th>Provider</th>
                    <th>Runs</th>
                    <th>State</th>
                    <th>Usage</th>
                    <th>Health</th>
                  </tr>
                </thead>
                <tbody>
                  {(accounts.data.accounts as Account[]).map((a) => {
                    const busy = checkingHere(a.alias) || a.checking === true;
                    return (
                      <tr key={a.alias}>
                        <td data-label="Account">{a.alias}</td>
                        <td data-label="Provider">{a.provider}</td>
                        <td data-label="Runs">
                          {a.active_runs}/{a.max_runs}
                        </td>
                        <td data-label="State">
                          <span>{a.status ? a.status : accountState(a, now)}</span>
                          <FixLine a={a} />
                        </td>
                        <td data-label="Usage">{usageText(a)}</td>
                        <td data-label="Health">
                          {a.health_detail && (
                            <div className="muted small">{a.health_detail}</div>
                          )}
                          {busy && <div className="muted small">checking…</div>}
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => {
                              if (!busy) check.mutate(a.alias);
                            }}
                          >
                            Check now
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
            {check.isError && (
              <p role="alert">
                {check.variables}: {check.error.message}
              </p>
            )}
          </>
        )}
      </section>
    </div>
  );
}

import { useAccounts, useMe, useRepos } from "../api/queries";
import type { Capacity } from "../api/types";

type Account = Capacity["accounts"][number];

/** Cooldowns are stored, not cleared: one that has passed means ready. */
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

/** Read-only: who is looking, run capacity, repositories, this build.
 * Access is Tailscale only (no sign-in) and there is no Web Push, so the
 * page has no actions. Only named fields are shown; nothing else the API
 * might return (config paths, ids) reaches the screen. */
export function Settings() {
  const me = useMe();
  const accounts = useAccounts();
  const repos = useRepos();
  const now = new Date();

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
              <table aria-labelledby="capacity-heading">
                <thead>
                  <tr>
                    <th>Account</th>
                    <th>Provider</th>
                    <th>Runs</th>
                    <th>State</th>
                  </tr>
                </thead>
                <tbody>
                  {accounts.data.accounts.map((a) => (
                    <tr key={a.alias}>
                      <td>{a.alias}</td>
                      <td>{a.provider}</td>
                      <td>
                        {a.active_runs}/{a.max_runs}
                      </td>
                      <td>{accountState(a, now)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </>
        )}
      </section>
    </div>
  );
}

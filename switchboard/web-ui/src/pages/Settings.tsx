import { CapacityBar, type CapacityAccount } from "../components/CapacityBar"; // P2e Task 7
import { useState } from "react";
import { useAccountChecks, useCheckAccount, type CheckPoll } from "../api/queries";
import type { Account, Repo } from "../api/types";
import { HealthDot } from "../components/HealthDot"; // repolish Task 22
import { ErrorNotice, plainError } from "../components/Notice";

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
 * (a cooldown ends by itself) is labelled so, with its warning. */
function FixLine({ a }: { a: Account }) {
  if (!a.fix || !a.status || a.status === "ready") return null;
  const warning = a.fix_warning || (a.status.startsWith("cooling") ? COOLING_WARNING : null);
  return (
    <div className="fix-row">
      {warning && <div className="warn small">{warning}</div>}
      <div className="fix-line small">
        <span className="muted">{warning ? "override:" : "fix:"}</span>{" "}
        <code className="fix-command">{a.fix}</code> <CopyFix alias={a.alias} text={a.fix} />
      </div>
    </div>
  );
}

// repolish Task 22
const upTo = (seconds: number): string =>
  seconds < 60 ? `up to ${seconds} s` : `up to ${Math.round(seconds / 60)} min`;
// end repolish Task 22

// M4 Task 19
/** A repo's delivery settings from repos.yaml, read-only (they change in
 * the file, not here). Older payloads carry none of the fields. */
export function RepoDelivery({ repo, sameChecks = false }: { repo: Repo; sameChecks?: boolean }) {  // P2e Task 9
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
      {sameChecks && commands !== null ? (
        // P2e Task 9
        <p className="muted small">Checks: same as all repositories.</p>
      ) : commands === null ? (
        <p className="muted small">
          No validation commands: deliveries are refused until repos.yaml has a validation block.
        </p>
      ) : (
        // repolish Task 22: checks by name; the raw commands sit in a closed disclosure
        <>
          <ul className="small commands" aria-label="Checks before delivery">
            {commands.map((c) => (
              <li key={c.name}>
                <strong>{c.name}</strong>
                <span className="muted">
                  {" · "}
                  {c.required ? "required" : "optional"}
                  {c.network && " · needs network"}
                  {` · ${upTo(c.timeout_seconds)}`}
                </span>
              </li>
            ))}
          </ul>
          <details className="manual">
            <summary>Advanced</summary>
            <ul className="small commands" aria-label="Validation commands">
              {commands.map((c) => (
                <li key={c.name}>
                  <strong>{c.name}</strong> <code>{c.run.join(" ")}</code>
                  {c.cwd && c.cwd !== "." && <span className="muted">{` · in ${c.cwd}`}</span>}
                </li>
              ))}
            </ul>
          </details>
        </>
      )}
    </section>
  );
}
// end M4 Task 19

// repolish Task 21: Settings is six pages (pages/settings/*); this file keeps the shared cards
interface Props {
  /** How accounts are refetched while a check is still running (default:
   * see `CheckPoll`). */
  checkPoll?: CheckPoll;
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
      .catch((error: Error) => setErrors((e) => ({ ...e, [alias]: plainError(error) })))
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

/** The Accounts card: run capacity and per-account health. Check now is the
 * only action; enable, disable and login stay CLI-only. Only named fields
 * are shown; nothing else the API returns (config paths, ids) reaches the
 * screen. */
export function AccountsCard({ checkPoll }: Props = {}) {
  const { accounts, givenUp, restart } = useAccountChecks(checkPoll);
  const checks = useChecks(restart);
  const now = new Date();
  // P2e Task 7: the one capacity view, matched to each card by alias
  const capacityOf = (alias: string) => accounts.data?.capacity?.find((c) => c.alias === alias);

  return (
  <section className="card" aria-labelledby="capacity-heading">
    <h2 id="capacity-heading">Accounts</h2>
    {accounts.isError && <ErrorNotice error={accounts.error} onRetry={() => void accounts.refetch()} />}
    {accounts.data && (
      <>
        <p className="muted">
          {accounts.data.active_runs} of {accounts.data.max_concurrent_runs} run slots in use
        </p>
        {accounts.data.accounts.length === 0 ? (
          <p className="muted">No accounts configured.</p>
        ) : (
          // repolish Task 22: one card per account (health, running count,
          // usage meters, Check now); the fix line sits under it.
          <>
          <div className="account-cards">
            {(accounts.data.accounts as Account[]).map((a) => {
              // A server-side check polled past its limit is given up:
              // the card can be checked again.
              const stale = a.checking === true && givenUp(a.alias);
              const busy = checks.pending.has(a.alias) || (a.checking === true && !stale);
              const health = busy ? "checking" : (a.health ?? (a.usable ? "ok" : "auth"));
              const id = `account-${a.alias}`;
              const checkButton = (
                <button
                  type="button"
                  className="nowrap"
                  aria-label={`Check ${a.alias} now`}
                  disabled={busy}
                  onClick={() => checks.run(a.alias)}
                >
                  Check now
                </button>
              );
              return (
                <section className="account-card" key={a.alias} aria-labelledby={id}>
                  <div className="account-head">
                    <h3 id={id}>
                      <span className="nowrap">{a.alias}</span>
                    </h3>
                    <HealthDot health={health} action={checkButton} />
                  </div>
                  <p className="muted small">
                    {/* account emails: which login this account is */}
                    {a.provider} · {a.email ? `${a.email} · ` : ""}
                    {a.status ? a.status : accountState(a, now)}
                  </p>
                  <p>
                    {a.active_runs} of {a.max_runs} running
                  </p>
                  {/* P2e Task 7 */}
                  {capacityOf(a.alias) && <CapacityBar account={capacityOf(a.alias) as CapacityAccount} now={now} showName={false} />}
                  {/* end P2e Task 7 */}
                  {a.health_detail && (
                    <div className="muted small health-detail">{a.health_detail}</div>
                  )}
                  {busy && <div className="muted small">checking…</div>}
                  {stale && !busy && (
                    <div className="muted small">
                      still checking on the server; Check now to look again
                    </div>
                  )}
                  <FixLine a={a} />
                </section>
              );
            })}
          </div>
          </>
        )}
        {Object.entries(checks.errors).map(([alias, message]) => (
          <p role="alert" key={alias}>
            {alias}: {message}
          </p>
        ))}
      </>
    )}
  </section>
  );
}
// end repolish Task 21

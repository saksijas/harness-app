// 081: the CI watcher's table under a task's PR row: each check with an icon
// and a word, the failing step's saved log (last lines, and the full file),
// the CI state, and Poll now / Re-watch (only while the PR is watched: not
// once merged, closed, paused or stopped). Shown only while the watcher is on
// (`pr_watch.ci.enabled`). Every text is Core's or CI's, escaped by React.
import { useCi, useCiAction } from "../api/queries";
import type { CiCheck, CiView } from "../api/types";
import { Badge, Button, type Tone } from "./ui";
import { ErrorNotice } from "./Notice";
import { isHttpsUrl } from "./PrLink";

const STATES: Record<string, { word: string; tone: Tone }> = {
  ci_watching: { word: "Watching CI", tone: "working" },
  ci_fixing: { word: "Fixing CI", tone: "attention" },
  ci_green: { word: "CI green", tone: "success" },
};

/** A check's status in words (never colour alone). */
export function checkStatus(c: CiCheck): { word: string; tone: Tone } {
  if (c.gone) return { word: "No longer reported", tone: "neutral" };
  if (c.hold && c.bucket === "pending") return c.approved ? { word: "Approved", tone: "working" } : { word: "On hold", tone: "attention" };
  const base: Record<string, { word: string; tone: Tone }> = {
    pass: { word: "Passed", tone: "success" },
    fail: { word: "Failed", tone: "danger" },
    cancel: { word: "Cancelled", tone: "danger" },
    pending: { word: "Running", tone: "working" },
    skipping: { word: "Skipped", tone: "neutral" },
  };
  const s = base[c.bucket] ?? { word: c.bucket, tone: "neutral" as Tone };
  return c.ignored ? { word: `${s.word} · ignored`, tone: "neutral" } : s;
}

function bytesWord(n: number | null | undefined): string {
  if (!n) return "";
  return n >= 1000 ? `${Math.round(n / 1000)} KB` : `${n} B`;
}

function LogCell({ watchId, c }: { watchId: string; c: CiCheck }) {
  const log = c.log;
  if (!log) return <span className="muted">-</span>;
  if (!log.saved) return <span className="muted">{log.note ?? "No log"}</span>;
  const href = `/api/pr-watches/${encodeURIComponent(watchId)}/ci/log?name=${encodeURIComponent(c.name)}`;
  return (
    <div className="ci-log">
      {log.tests.length > 0 && <p className="ci-log-tests">Failing: {log.tests.join(", ")}</p>}
      <details>
        <summary>
          Last lines{log.step ? ` of ${log.step}` : ""}
          {log.bytes ? <span className="muted"> · {bytesWord(log.bytes)}</span> : null}
        </summary>
        <pre className="ci-log-tail">{log.tail.join("\n")}</pre>
      </details>
      <a href={href} target="_blank" rel="noreferrer noopener">
        Full log
      </a>
    </div>
  );
}

/** The table for a loaded view (exported for the gallery and tests). */
export function CiTableView({
  watchId,
  view,
  busy,
  onAction,
}: {
  watchId: string;
  view: CiView;
  busy: "poll" | "rewatch" | null;
  onAction: (verb: "poll" | "rewatch") => void;
}) {
  const state = view.watching && view.state ? STATES[view.state] : null;
  const flaky = (c: CiCheck) => c.flips >= 2 && !c.gone;
  return (
    <section className="ci-table" aria-label="CI checks">
      <div className="ci-table-head">
        <h3>CI</h3>
        {state && <Badge tone={state.tone}>{state.word}</Badge>}
        {view.watching && (
          <div className="ci-table-actions">
            <Button loading={busy === "poll"} disabled={busy !== null && busy !== "poll"} onClick={() => onAction("poll")}>
              Poll now
            </Button>
            <Button loading={busy === "rewatch"} disabled={busy !== null && busy !== "rewatch"} onClick={() => onAction("rewatch")}>
              Re-watch
            </Button>
          </div>
        )}
      </div>
      {view.note && <p className="muted">{view.note}</p>}
      {view.rows.length === 0 ? (
        <p className="muted">No checks reported yet.</p>
      ) : (
        <table role="table" className="accounts ci-checks" aria-label="Checks">
          <thead role="rowgroup">
            <tr role="row">
              {["Check", "Status", "Log", "Link"].map((h) => (
                <th role="columnheader" key={h}>
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody role="rowgroup">
            {view.rows.map((c) => {
              const s = checkStatus(c);
              return (
                <tr role="row" key={c.name} data-gone={c.gone || undefined}>
                  <td role="cell" data-label="Check" className="ci-check-name">
                    {c.name}
                  </td>
                  <td role="cell" data-label="Status">
                    <span className="ci-status">
                      <Badge tone={s.tone}>{s.word}</Badge>
                      {flaky(c) && <Badge tone="attention">Flaky</Badge>}
                    </span>
                  </td>
                  <td role="cell" data-label="Log">
                    <LogCell watchId={watchId} c={c} />
                  </td>
                  <td role="cell" data-label="Link">
                    {c.link && isHttpsUrl(c.link) ? (
                      <a href={c.link} target="_blank" rel="noreferrer noopener" aria-label={`Open ${c.name} in CI`}>
                        Open
                      </a>
                    ) : (
                      <span className="muted">-</span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      {view.approvals.length > 0 && (
        <ul className="ci-approvals">
          {view.approvals.map((a) => {
            const badge = approvalBadge(a);
            return (
              <li key={`${a.workflow_id ?? ""}-${a.name}-${a.at}`}>
                <Badge tone={badge.tone}>{badge.word}</Badge> {a.name}
                {!a.ok && <span className="muted"> · {approvalWhy(a)}</span>}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

type Approval = CiView["approvals"][number];

const APPROVAL_WORDS: Record<string, string> = {
  head_moved: "the PR moved on; approved only for the head CI ran on",
  not_on_hold: "it was not on hold any more",
  no_workflow_link: "the check has no CircleCI workflow link",
  likely_approved: "the approve's reply was lost, and the hold is no longer waiting",
  sending: "the approve was sent; its reply has not come back",
};

// why an approve failed (ci_approvals.error): fixed phrases, never CI's text
const ERROR_WORDS: Record<string, string> = {
  auth: "CircleCI refused the token",
  no_token: "no CircleCI token is set",
  down: "CircleCI did not answer",
  timeout: "CircleCI timed out",
  junk: "CircleCI's answer was not as expected",
  not_found: "CircleCI does not know the workflow",
  github: "GitHub could not be read",
  reply_lost: "the approve was sent but its reply was lost",
};

export function approvalBadge(a: Approval): { word: string; tone: Tone } {
  if (a.ok) return { word: "Approved", tone: "success" };
  if (a.status === "likely_approved") return { word: "Likely approved", tone: "success" };
  return { word: "Not approved", tone: "attention" };
}

export function approvalWhy(a: Approval): string {
  if (a.status === "error" || a.status === "failed") {
    const why = ERROR_WORDS[a.error ?? ""] ?? "CircleCI did not answer";
    if (a.status === "error") return `${why}; trying again`;
    return a.error === "auth" || a.error === "no_token" ? `${why}; fix it, then Re-watch` : `${why}; gave up after three tries`;
  }
  return APPROVAL_WORDS[a.status] ?? a.status;
}

export function CiTable({ watchId }: { watchId: string }) {
  const ci = useCi(watchId);
  const act = useCiAction(watchId);
  if (ci.isError) return <ErrorNotice error={ci.error} title="Could not load the CI checks" onRetry={() => void ci.refetch()} />;
  if (!ci.data || !ci.data.enabled) return null;
  const busy = act.isPending ? (act.variables ?? null) : null;
  return (
    <>
      <CiTableView watchId={watchId} view={ci.data} busy={busy} onAction={(verb) => act.mutate(verb)} />
      {act.isError && <ErrorNotice error={act.error} title="Could not poll CI" />}
    </>
  );
}

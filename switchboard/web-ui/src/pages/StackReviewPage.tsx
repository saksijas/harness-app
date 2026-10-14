import { useEffect, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { ApiError } from "../api/client";
import {
  useCheckStackReview,
  useQuestion,
  useRerunStackReview,
  useStackExport,
  useStackReview,
  useStartStackReview,
} from "../api/queries";
import type { StackCombined, StackPr, StackReview, StackSnapshot } from "../api/types";
import { ExecutorChip } from "../components/ExecutorChip"; // M5 Task 11
import { QuestionCard } from "../components/QuestionCard";
import { GhLink, StackFinding } from "../components/StackFinding";
import { stackRefusalOf } from "../components/StackRequestForm";
import { fullStamp, relativeTime } from "../lib/chatTime"; // repolish final fix (C-m2): "just now", never "0s ago"
import {
  changedPrs,
  freshnessLabel,
  pollMs,
  shortSha,
  stepLabel,
  verdictLine,
} from "../lib/stack";
import { ErrorNotice, Notice, plainError } from "../components/Notice";
import { CardSkeleton } from "../components/Skeleton";
import { useConfirm } from "../components/ConfirmDialog";

/** M4b Task 16: one stack review (phone first, one column).
 *
 * Header: repo, PR chips in order, freshness badge, snapshot time and
 * reviewers; Check now / Rerun / Export. Body: progress (the waiting reason
 * or the pending gate or failure question), one card per PR, the
 * cross-stack card, history.
 *
 * Ruling S6: PR titles, authors, branch names, commit subjects, file paths,
 * verdict summaries and findings are React text only (no Markdown renderer,
 * no HTML). Links come only from the API's `url`, `compare_url`,
 * `permalink` and `commit_url` fields and only when they are
 * https://github.com/ links (`GhLink`); anything else shows as text. */
export function StackReviewPage() {
  const { reviewId = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const snapshotParam = params.get("snapshot") ?? undefined;
  const review = useStackReview(reviewId, snapshotParam, pollMs);
  if (review.isPending) return <CardSkeleton />;
  if (review.isError) {
    const missing = review.error instanceof ApiError && review.error.status === 404;
    return missing ? (
      <Notice tone="error">Stack review not found.</Notice>
    ) : (
      <ErrorNotice error={review.error} onRetry={() => void review.refetch()} />
    );
  }
  const r = review.data;
  const s = r.snapshot;
  const older = Boolean(snapshotParam && s && r.history[0] && r.history[0].id !== s.id);
  return (
    <div className="stack-review">
      <StackHeader review={r} snapshot={snapshotParam} onLatest={() => setParams({})} />
      {older && (
        <p className="banner">
          This is an older snapshot. <Link to={`/stack-reviews/${r.id}`}>Open the latest</Link>
        </p>
      )}
      {!s && <DraftNotice review={r} />}
      {s && s.freshness === "stale" && (
        <StaleBanner review={r} snapshot={s} onLatest={() => setParams({})} />
      )}
      {s && <Progress snapshot={s} />}
      {s?.prs.map((pr) => <PrCard key={pr.number} pr={pr} />)}
      {s?.combined && <CombinedCard combined={s.combined} />}
      {r.history.length > 1 && <History review={r} current={s?.id} />}
    </div>
  );
}

const CHECK_COOLDOWN_MS = 10_000;

function StackHeader({
  review,
  snapshot,
  onLatest,
}: {
  review: StackReview;
  snapshot: string | undefined;
  onLatest: () => void;
}) {
  const s = review.snapshot;
  // M4b final fix 10: the snapshot shown is the one checked; never while
  // the review runs (its finish checks it).
  const check = useCheckStackReview(review.id, snapshot);
  const moving = Boolean(s && MOVING_STATUSES.includes(s.workflow_status));
  const [cooling, setCooling] = useState(false);
  const [exporting, setExporting] = useState(false);
  useEffect(() => {
    if (!cooling) return;
    const timer = setTimeout(() => setCooling(false), CHECK_COOLDOWN_MS);
    return () => clearTimeout(timer);
  }, [cooling]);
  const reviewers = (["pr", "stack"] as const)
    .map((slot) => {
      const p = review.personas[slot];
      return p ? `${p.name} (${p.runtime}) ${slot === "pr" ? "per PR" : "whole stack"}` : "";
    })
    .filter(Boolean);
  return (
    <section className="card stack-head" aria-label="Stack review">
      <h2>Stack review</h2>
      <p className="plain">{review.repo_slug}</p>
      <p className="chips">
        {review.prs.map((p, i) => (
          <span key={p.number}>
            {i > 0 && " → "}
            <GhLink url={p.url}>#{p.number}</GhLink>
          </span>
        ))}
      </p>
      {s && (
        <p className="small">
          <span className={`badge freshness-${s.freshness}`}>{freshnessLabel(s)}</span>{" "}
          <span className="muted">
            {/* repolish final fix (C-m2) */}
            Snapshot {s.seq} · taken <span title={fullStamp(s.taken_at)}>{relativeTime(s.taken_at)}</span>
            {s.checked_at && (
              <>
                {" · checked "}
                <span title={fullStamp(s.checked_at)}>{relativeTime(s.checked_at)}</span>
              </>
            )}
            {/* end repolish final fix */}
          </span>
        </p>
      )}
      {reviewers.length > 0 && <p className="muted small plain">Reviewers: {reviewers.join(" · ")}</p>}
      {/* M5 Task 11 */}
      {s?.executor && (
        <p className="small executor-line">
          <ExecutorChip executor={s.executor} />
        </p>
      )}
      {/* end M5 Task 11 */}
      {s && (
        <p className="small">
          <Link to={`/tasks/${s.task_id}`}>Open the task (runs and activity)</Link>
        </p>
      )}
      {s && (
        <div className="actions">
          <button
            type="button"
            disabled={cooling || check.isPending || moving}
            title={moving ? "Checked when the review finishes" : undefined}
            onClick={() => {
              setCooling(true);
              check.mutate();
            }}
          >
            Check now
          </button>
          <RerunButton review={review} onDone={onLatest} />
          <button type="button" aria-expanded={exporting} onClick={() => setExporting((x) => !x)}>
            Export
          </button>
        </div>
      )}
      {check.error && <CheckNote error={check.error} />}
      {s && exporting && <ExportSheet review={review} snapshot={s} />}
    </section>
  );
}

const MOVING_STATUSES = ["active", "waiting_operator"];

/** M4b final fix 10: why Check now did not check (429 too soon, 409
 * running), visible with its fix. */
function CheckNote({ error }: { error: Error }) {
  const refusal = stackRefusalOf(error);
  return (
    <div role="status" aria-label="Check now" className="plain">
      <p>{refusal ? refusal.reason : plainError(error)}</p>
      {refusal?.fix && <p>Fix: {refusal.fix}</p>}
    </div>
  );
}

/** M4b final fix 7: the request form, prefilled with these PRs in order. */
export function newReviewHref(slug: string, order: number[]): string {
  const prs = order.map((n) => `https://github.com/${slug}/pull/${n}`).join("\n");
  return `/tasks/new?${new URLSearchParams({ mode: "review_stack", prs }).toString()}`;
}

const DEAD_ENDS = ["wrong_order", "not_open"];

const RUNNING = "A review of this stack is running";

function refusalText(error: Error): { reason: string; fix: string } {
  const refusal = stackRefusalOf(error);
  if (error instanceof ApiError && error.status === 409 && refusal?.kind === "running") {
    return { reason: RUNNING, fix: "" };
  }
  return refusal ? { reason: refusal.reason, fix: refusal.fix } : { reason: plainError(error), fix: "" };
}

function RefusalAlert({ error, review }: { error: Error; review: StackReview }) {
  const { reason, fix } = refusalText(error);
  // M4b final fix 7: a start or rerun refused for the stored list (wrong
  // order, a PR no longer open) is not a dead end: a new review, prefilled.
  const refusal = stackRefusalOf(error);
  const order = refusal && DEAD_ENDS.includes(refusal.kind) ? refusal.suggested_order : null;
  return (
    <div role="alert" className="plain">
      <p>{reason}</p>
      {fix && <p>Fix: {fix}</p>}
      {order && order.length > 0 && (
        <Link className="button" to={newReviewHref(review.repo_slug, order)}>
          New stack review with {order.map((n) => `#${n}`).join(", ")}
        </Link>
      )}
    </div>
  );
}

function RerunButton({ review, onDone, label = "Rerun" }: { review: StackReview; onDone: () => void; label?: string }) {
  const rerun = useRerunStackReview(review.id);
  const { confirm, dialog } = useConfirm();
  return (
    <>
      {dialog}
      <button
        type="button"
        disabled={rerun.isPending}
        onClick={() => {
          void confirm({
            title: "Review the stack again?",
            consequence: "Switchboard takes a new snapshot of the stack and reviews it from the start.",
            confirmLabel: "Review again",
          }).then((ok) => {
            if (ok) rerun.mutate(undefined, { onSuccess: onDone });
          });
        }}
      >
        {label}
      </button>
      {rerun.error && <RefusalAlert error={rerun.error} review={review} />}
    </>
  );
}

function ExportSheet({ review, snapshot }: { review: StackReview; snapshot: StackSnapshot }) {
  const [pr, setPr] = useState<number | null>(null);
  const [copied, setCopied] = useState(false);
  const area = useRef<HTMLTextAreaElement>(null);
  const exported = useStackExport(review.id, snapshot.id, pr, true);
  const query = new URLSearchParams({ snapshot: snapshot.id });
  if (pr !== null) query.set("pr", String(pr));
  const href = `/api/stack-reviews/${encodeURIComponent(review.id)}/export.md?${query.toString()}`;
  const copy = async () => {
    const text = exported.data ?? "";
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      // No clipboard API (plain http, old browser): select it for the user.
      area.current?.select();
      document.execCommand("copy");
    }
    setCopied(true);
  };
  return (
    <section className="sheet stack-export" aria-label="Exported review">
      <label htmlFor="stack-export-pr">Export</label>
      <select
        id="stack-export-pr"
        value={pr === null ? "" : String(pr)}
        onChange={(event) => {
          setCopied(false);
          setPr(event.target.value === "" ? null : Number(event.target.value));
        }}
      >
        <option value="">The whole stack</option>
        {snapshot.prs.map((p) => (
          <option key={p.number} value={p.number}>
            PR #{p.number} only
          </option>
        ))}
      </select>
      {exported.isError && <ErrorNotice error={exported.error} onRetry={() => void exported.refetch()} />}
      <textarea
        ref={area}
        className="mono"
        aria-label="Exported Markdown"
        readOnly
        rows={12}
        value={exported.data ?? ""}
      />
      <div className="actions">
        <button type="button" disabled={!exported.data} onClick={() => void copy()}>
          Copy
        </button>
        <a className="button" href={href} download={`stack-review-${review.id}.md`}>
          Download export.md
        </a>
      </div>
      {copied && <p className="muted small" role="status">Copied.</p>}
      <p className="muted small">Paste it into GitHub yourself: Switchboard posts nothing.</p>
    </section>
  );
}

function DraftNotice({ review }: { review: StackReview }) {
  const start = useStartStackReview(review.id);
  return (
    <section className="card" aria-label="Draft">
      <p>
        <strong>Not started</strong>
      </p>
      <p className="muted small">Start takes a snapshot of the stack from GitHub and reviews it.</p>
      <div className="actions">
        <button type="button" className="primary" disabled={start.isPending} onClick={() => start.mutate()}>
          Start
        </button>
        {review.draft_task_id && <Link to={`/tasks/${review.draft_task_id}`}>Open the task</Link>}
      </div>
      {start.error && <RefusalAlert error={start.error} review={review} />}
    </section>
  );
}

function StaleBanner({
  review,
  snapshot,
  onLatest,
}: {
  review: StackReview;
  snapshot: StackSnapshot;
  onLatest: () => void;
}) {
  const prs = changedPrs(snapshot);
  const who =
    prs.length === 0
      ? "The stack"
      : `${prs.length === 1 ? "PR" : "PRs"} ${prs.map((n) => `#${n}`).join(", ")}`;
  return (
    <div className="banner" role="status" aria-label="Stale review">
      <p>{who} changed after this review. Findings may no longer apply.</p>
      {/* M4b final fix 10: the rerun's snapshot is the latest: show it. */}
      <RerunButton review={review} onDone={onLatest} />
    </div>
  );
}

const STATUS_TEXT: Record<string, string> = {
  completed: "Review complete.",
  cancelled: "Cancelled.",
  manual: "Stopped.",
};

function Progress({ snapshot }: { snapshot: StackSnapshot }) {
  const running = snapshot.prs.find((p) => p.step_state === "running");
  const combinedRunning = snapshot.combined?.step_state === "running";
  const status = snapshot.workflow_status;
  let line = STATUS_TEXT[status] ?? "";
  if (status === "active") {
    line = running
      ? `Reviewing PR #${running.number}.`
      : combinedRunning
        ? "Reviewing the whole stack."
        : "Review in progress.";
  } else if (status === "waiting_operator") {
    line = "Waiting for you.";
  } else if (status === "cancelled") {
    line = cancelledLine(snapshot); // M4b final fix 14 (spec §12)
  }
  return (
    <section className="stack-progress" aria-label="Progress">
      {line && <p>{line}</p>}
      {snapshot.waiting_reason && <p className="muted plain">{snapshot.waiting_reason}</p>}
      {/* M4b final fix 8: the running reviewer's live activity. */}
      {snapshot.run_id && (
        <p className="small">
          <Link to={`/runs/${snapshot.run_id}`}>Open the running review's activity</Link>
        </p>
      )}
      {snapshot.question_id && <PendingQuestion id={snapshot.question_id} />}
    </section>
  );
}

/** "Cancelled after PR #12": the last PR reviewed before the cancel. */
function cancelledLine(snapshot: StackSnapshot): string {
  const done = snapshot.prs.filter((p) => p.step_state === "succeeded");
  const last = done[done.length - 1];
  return last ? `Cancelled after PR #${last.number}.` : "Cancelled before any PR was reviewed.";
}

function PendingQuestion({ id }: { id: string }) {
  const q = useQuestion(id);
  if (q.isPending) return <CardSkeleton label="Loading the question" />;
  if (q.isError) return <ErrorNotice error={q.error} onRetry={() => void q.refetch()} />;
  return <QuestionCard question={q.data} />;
}

function StepBadge({ state }: { state: string | null }) {
  return <span className={`badge step-${state ?? "none"}`}>{stepLabel(state)}</span>;
}

function Verdict({ verdict, summary, findings, notes }: {
  verdict: string | null;
  summary: string | null;
  findings: StackPr["findings"];
  notes: StackPr["notes"];
}) {
  const line = verdictLine(verdict, findings);
  return (
    <>
      {line && (
        <p>
          <strong>{line}</strong>
        </p>
      )}
      {summary && <p className="plain">{summary}</p>}
      {findings.length > 0 && (
        <ul className="stack-findings" aria-label="Findings">
          {findings.map((f) => (
            <li key={f.id}>
              <StackFinding finding={f} />
            </li>
          ))}
        </ul>
      )}
      {notes.length > 0 && (
        <>
          <h4>Notes</h4>
          <ul className="stack-findings" aria-label="Notes">
            {notes.map((f) => (
              <li key={f.id}>
                <StackFinding finding={f} />
              </li>
            ))}
          </ul>
        </>
      )}
    </>
  );
}

function PrCard({ pr }: { pr: StackPr }) {
  const flags = [
    pr.state !== "OPEN" ? pr.state.toLowerCase() : "",
    pr.is_draft ? "draft" : "",
    pr.is_cross_repo ? "from a fork" : "",
  ].filter(Boolean);
  return (
    <article className="card stack-pr" aria-label={`PR #${pr.number}`}>
      <header className="row">
        <h3>
          <GhLink url={pr.url}>PR #{pr.number}</GhLink>
        </h3>
        <StepBadge state={pr.step_state} />
      </header>
      <p className="plain">{pr.title}</p>
      <p className="muted small plain">
        by {pr.author}
        {flags.length > 0 && ` · ${flags.join(" · ")}`}
      </p>
      <p className="small plain">
        <code>{pr.base_ref}</code> ← <code>{pr.head_ref}</code>
      </p>
      <p className="small">
        <code>
          <GhLink url={pr.compare_url}>
            {shortSha(pr.diff_base_sha)}..{shortSha(pr.head_sha)}
          </GhLink>
        </code>{" "}
        <span className="muted">
          +{pr.insertions} −{pr.deletions}
        </span>
      </p>
      {pr.agent_config_paths.length > 0 && (
        // M4S final fix E (was M4S Task 18's "agent or CI configuration"): a
        // stack snapshot keeps the reviewing agent's configuration only.
        <p className="small warn plain">Changes agent configuration: {pr.agent_config_paths.join(", ")}</p>
      )}
      <details>
        <summary>
          {pr.commits_total} commit{pr.commits_total === 1 ? "" : "s"}
        </summary>
        <ul className="small stack-list">
          {pr.commits.map((c) => (
            <li key={c.sha} className="plain">
              <code>
                <GhLink url={c.url}>{shortSha(c.sha)}</GhLink>
              </code>{" "}
              {c.subject}
            </li>
          ))}
          {pr.commits_total > pr.commits.length && (
            <li className="muted">and {pr.commits_total - pr.commits.length} more</li>
          )}
        </ul>
      </details>
      <details>
        <summary>
          {pr.files_total} file{pr.files_total === 1 ? "" : "s"}
        </summary>
        <ul className="small stack-list">
          {pr.files.map((f) => (
            <li key={f.path} className="plain">
              <code>{f.path}</code>{" "}
              <span className="muted">
                {f.added === null ? "binary" : `+${f.added} −${f.deleted ?? 0}`}
              </span>
            </li>
          ))}
          {pr.files_total > pr.files.length && (
            <li className="muted">and {pr.files_total - pr.files.length} more</li>
          )}
        </ul>
      </details>
      <Verdict verdict={pr.verdict} summary={pr.summary_plain} findings={pr.findings} notes={pr.notes} />
    </article>
  );
}

function CombinedCard({ combined }: { combined: StackCombined }) {
  return (
    <article className="card stack-pr" aria-label="Whole stack">
      <header className="row">
        <h3>Whole stack</h3>
        <StepBadge state={combined.step_state} />
      </header>
      <Verdict
        verdict={combined.verdict}
        summary={combined.summary_plain}
        findings={combined.findings}
        notes={combined.notes}
      />
    </article>
  );
}

function History({ review, current }: { review: StackReview; current: string | undefined }) {
  return (
    <section className="stack-history" aria-label="History">
      <h3>History</h3>
      <ul>
        {review.history.map((h, i) => {
          const text = `Snapshot ${h.seq} · ${h.workflow_status} · ${h.freshness} · ${h.findings} finding${h.findings === 1 ? "" : "s"}${h.critical ? ` (${h.critical} critical)` : ""} · ${relativeTime(h.taken_at)}`; // repolish final fix (C-m2)
          const to = i === 0 ? `/stack-reviews/${review.id}` : `/stack-reviews/${review.id}?snapshot=${h.id}`;
          return (
            <li key={h.id}>
              {h.id === current ? <span>{text} (shown)</span> : <Link to={to}>{text}</Link>}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

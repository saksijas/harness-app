import { Link } from "react-router";
import { useInbox } from "../api/queries";
import type { ActiveRun, Overview, Question } from "../api/types";
import type { StackReviewItem } from "../api/types"; // M4b Task 16
import { fullStamp, relativeTime } from "../lib/chatTime"; // repolish Task 7
import { roleName } from "../lib/status"; // repolish Task 7
import { LinearIssues, useLinearNeedsYou } from "./LinearIssues"; // M4L Task 12
import { PrLink } from "./PrLink";
import { questionLabel } from "./QuestionCard";

/** The one inbox: what waits on the operator, in three groups.
 *
 * - Needs you: pending questions other than failures.
 * - Ready to inspect: runs that finished their turn (idle) with nothing pending.
 * - Failures: failure questions, and failed runs that have none.
 * - Delivered (M4 Task 19): delivered workflows with their PR links.
 *
 * Workflow questions (plan gate, agent-config gate, failures, the cap) sit
 * in the same groups and name their task.
 *
 * Read-only on purpose: entries link to the question or run; nothing here
 * answers (no a/d shortcuts, so a key can never hit a question the operator
 * has not opened). Agent text is React text only. */
export function Inbox({ overview }: { overview: Overview }) {
  const inbox = useInbox();
  const titles = new Map(overview.runs.map((r) => [r.id, r.title || r.task_id]));
  const questions = inbox.data?.questions ?? [];
  const needs = questions.filter((q) => q.kind !== "failure");
  const failureQuestions = questions.filter((q) => q.kind === "failure");
  const explained = new Set(failureQuestions.map((q) => q.run_id));
  const failedRuns = overview.runs.filter((r) => r.status === "failed" && !explained.has(r.id));
  const ready = overview.runs.filter((r) => r.status === "idle" && !r.pending_question_id);
  const loading = inbox.isPending && <p className="muted">Loading…</p>;
  const delivered = inbox.data?.delivered ?? []; // M4 Task 19 (older payloads: none)
  const stackReviews = inbox.data?.stack_reviews ?? []; // M4b Task 16 (older payloads: none)
  const linearWaiting = useLinearNeedsYou().length; // M4L Task 12

  return (
    <section className="inbox" aria-label="Inbox groups"> {/* repolish Task 5: the page owns the one "Inbox" heading */}
      {inbox.isError && <p role="alert">{inbox.error.message}</p>}

      <section aria-labelledby="needs-heading">
        <h3 id="needs-heading">Needs you</h3>
        {loading}
        {inbox.isSuccess && needs.length === 0 && linearWaiting === 0 && (
          <p className="muted">Nothing waits on you.</p>
        )}
        <ul>
          {needs.map((q) => (
            <QuestionItem key={q.id} question={q} title={questionTitle(q, titles)} />
          ))}
        </ul>
        {/* M4L Task 12 */}
        <LinearIssues filter="needs_you" />
        {/* end M4L Task 12 */}
      </section>

      <section aria-labelledby="ready-heading">
        <h3 id="ready-heading">Ready to inspect</h3>
        {ready.length === 0 && stackReviews.length === 0 && (
          <p className="muted">Nothing to inspect.</p>
        )}
        <ul>
          {ready.map((r) => (
            <RunItem key={r.id} run={r} />
          ))}
          {/* M4b Task 16 */}
          {stackReviews.map((s) => (
            <StackReviewRow key={s.id} item={s} />
          ))}
          {/* end M4b Task 16 */}
        </ul>
      </section>

      <section aria-labelledby="failures-heading">
        <h3 id="failures-heading">Stuck</h3> {/* repolish Task 7 */}
        {loading}
        {inbox.isSuccess && failureQuestions.length + failedRuns.length === 0 && (
          <p className="muted">Nothing is stuck.</p>
        )}
        <ul>
          {failureQuestions.map((q) => (
            <QuestionItem key={q.id} question={q} title={questionTitle(q, titles)} />
          ))}
          {failedRuns.map((r) => (
            <RunItem key={r.id} run={r} />
          ))}
        </ul>
      </section>

      {/* M4 Task 19: delivered workflows and their pull requests. */}
      <section aria-labelledby="delivered-heading">
        <h3 id="delivered-heading">Ready to review</h3> {/* repolish Task 7 */}
        {loading}
        {inbox.isSuccess && delivered.length === 0 && (
          <p className="muted">No pull requests yet.</p>
        )}
        <ul>
          {delivered.map((d) => (
            <li key={d.workflow_id ?? d.task_id}>
              <Link to={`/tasks/${d.task_id}`}>{d.title}</Link>
              <div className="muted small">
                <PrLink url={d.pr.url} number={d.pr.number} />
                {d.pr.not_approved
                  ? " · draft, not approved"
                  : d.pr.draft
                    ? " · draft"
                    : " · ready for review"}
                {d.delivered_at && <> · <span title={fullStamp(d.delivered_at)}>{relativeTime(d.delivered_at)}</span></>}
              </div>
            </li>
          ))}
        </ul>
      </section>
      {/* end M4 Task 19 */}

      <p className="small">
        <Link to="/questions">All questions</Link>
        {" · "}
        <Link to="/chat">Chat with the orchestrator</Link>
      </p>
    </section>
  );
}

// M4 Task 9: a workflow question has no run; it carries its task title.
function questionTitle(q: Question, titles: Map<string, string>): string | undefined {
  return q.run_id ? titles.get(q.run_id) : (q.task_title ?? undefined);
}
// end M4 Task 9

function QuestionItem({ question, title }: { question: Question; title?: string }) {
  return (
    <li>
      <Link to={`/questions/${question.id}`}>{questionLabel(question)}</Link>
      <div className="muted small">
        {question.kind} · {title ?? question.run_id ?? question.workflow_id} · <span title={fullStamp(question.created_at)}>{relativeTime(question.created_at)}</span>
      </div>
    </li>
  );
}

// M4b Task 16: a completed stack review (last 7 days) and its latest snapshot.
function StackReviewRow({ item }: { item: StackReviewItem }) {
  const latest = item.latest;
  const findings = latest
    ? `${latest.findings} finding${latest.findings === 1 ? "" : "s"}${latest.critical ? ` (${latest.critical} critical)` : ""}`
    : "not started";
  return (
    <li>
      <Link to={`/stack-reviews/${item.id}`}>
        Stack review: {item.repo_slug} {item.numbers.map((n) => `#${n}`).join(" → ")}
      </Link>
      <div className="muted small">
        {findings}
        {latest && <> · {latest.freshness} · <span title={fullStamp(latest.taken_at)}>{relativeTime(latest.taken_at)}</span></>}
      </div>
    </li>
  );
}
// end M4b Task 16

function RunItem({ run }: { run: ActiveRun }) {
  return (
    <li>
      <Link to={`/runs/${run.id}`}>{run.title || run.id}</Link>
      <div className="muted small">
        {roleName(run.role)} · <span title={fullStamp(run.last_activity_at)}>{relativeTime(run.last_activity_at)}</span>
      </div>
    </li>
  );
}

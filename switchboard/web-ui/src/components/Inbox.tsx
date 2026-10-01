import { Link } from "react-router";
import { useInbox } from "../api/queries";
import type { ActiveRun, Overview, Question } from "../api/types";
import { ago } from "../lib/format";
import { questionLabel } from "./QuestionCard";

/** The one inbox: what waits on the operator, in three groups.
 *
 * - Needs you: pending questions other than failures.
 * - Ready to inspect: runs that finished their turn (idle) with nothing pending.
 * - Failures: failure questions, and failed runs that have none.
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
  const pending = overview.pending_questions;

  return (
    <section className="inbox" aria-labelledby="inbox-heading">
      <h2 id="inbox-heading">Inbox</h2>
      {inbox.isError && <p role="alert">{inbox.error.message}</p>}

      <section aria-labelledby="needs-heading">
        <h3 id="needs-heading">Needs you</h3>
        {loading}
        {inbox.isSuccess && needs.length === 0 && (
          <p className="muted">Nothing waits on you.</p>
        )}
        <ul>
          {needs.map((q) => (
            <QuestionItem key={q.id} question={q} title={titles.get(q.run_id)} />
          ))}
        </ul>
        <p className="small">
          <Link to="/questions">
            {pending} pending question{pending === 1 ? "" : "s"}
          </Link>
        </p>
      </section>

      <section aria-labelledby="ready-heading">
        <h3 id="ready-heading">Ready to inspect</h3>
        {ready.length === 0 && <p className="muted">Nothing to inspect.</p>}
        <ul>
          {ready.map((r) => (
            <RunItem key={r.id} run={r} />
          ))}
        </ul>
      </section>

      <section aria-labelledby="failures-heading">
        <h3 id="failures-heading">Failures</h3>
        {loading}
        {inbox.isSuccess && failureQuestions.length + failedRuns.length === 0 && (
          <p className="muted">No failures.</p>
        )}
        <ul>
          {failureQuestions.map((q) => (
            <QuestionItem key={q.id} question={q} title={titles.get(q.run_id)} />
          ))}
          {failedRuns.map((r) => (
            <RunItem key={r.id} run={r} />
          ))}
        </ul>
      </section>

      <p>
        <Link to="/chat">Chat with the orchestrator</Link>
      </p>
    </section>
  );
}

function QuestionItem({ question, title }: { question: Question; title?: string }) {
  return (
    <li>
      <Link to={`/questions/${question.id}`}>{questionLabel(question)}</Link>
      <div className="muted small">
        {question.kind} · {title ?? question.run_id} · {ago(question.created_at)}
      </div>
    </li>
  );
}

function RunItem({ run }: { run: ActiveRun }) {
  return (
    <li>
      <Link to={`/runs/${run.id}`}>{run.title || run.id}</Link>
      <div className="muted small">
        {run.runtime} · {run.account ?? "no account"} · {run.status} · {ago(run.last_activity_at)}
      </div>
    </li>
  );
}

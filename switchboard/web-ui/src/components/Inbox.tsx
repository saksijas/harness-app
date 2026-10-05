import { Link } from "react-router";
import { useInbox } from "../api/queries";
import type { ActiveRun, Overview, Question } from "../api/types";
import { ago } from "../lib/format";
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
  const linearWaiting = useLinearNeedsYou().length; // M4L Task 12

  return (
    <section className="inbox" aria-labelledby="inbox-heading">
      <h2 id="inbox-heading">Inbox</h2>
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
            <QuestionItem key={q.id} question={q} title={questionTitle(q, titles)} />
          ))}
          {failedRuns.map((r) => (
            <RunItem key={r.id} run={r} />
          ))}
        </ul>
      </section>

      {/* M4 Task 19: delivered workflows and their pull requests. */}
      <section aria-labelledby="delivered-heading">
        <h3 id="delivered-heading">Delivered</h3>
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
                {d.delivered_at && ` · ${ago(d.delivered_at)}`}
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
        {question.kind} · {title ?? question.run_id ?? question.workflow_id} · {ago(question.created_at)}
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

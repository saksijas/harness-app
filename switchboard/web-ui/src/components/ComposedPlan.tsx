// plan view (spec 2026-11-04-composed-plan-view): a composed task's plan on
// /tasks/:id/plan. The text is the kept copy Core recorded for the approval
// (GET /api/tasks/{id}/plan), worker-written, so only the text-only Markdown
// renders it, without file links: its `path:line` references are at the
// plan's commit, not the agent's live worktree. Core's facts (state, commit,
// the blob check) sit outside the text, so a plan cannot make itself look
// approved. Phone first: one column, versions folded, the actions at the end
// of the read.
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo } from "react";
import { Link, useSearchParams } from "react-router";
import { keys, useComposedPlan, useQuestion } from "../api/queries";
import type { components } from "../api/schema";
import { ago } from "../lib/format";
import { Markdown } from "../lib/markdown";
import { ErrorNotice, Notice } from "./Notice";
import { QuestionCard } from "./QuestionCard";
import { CardSkeleton } from "./Skeleton";
import { Fold } from "./StageCard";

type Version = components["schemas"]["ComposedPlanVersionOut"];

/** The pill's words for a version's state ("Replaced by v3"). */
export function stateLabel(v: Version, count: number): string {
  switch (v.state) {
    case "asked":
      return "Waiting for you";
    case "approved":
      return "Approved";
    case "auto_approved":
      return "Auto-approved";
    case "replaced":
      return `Replaced by v${Math.min(v.version + 1, count)}`;
    default:
      return "Not asked";
  }
}

function pillClass(state: string): string {
  if (state === "asked") return "pill honey";
  if (state === "approved" || state === "auto_approved") return "pill ok";
  return "pill";
}

/** `?version=N`: null for none (the latest); anything but a whole number asks
 * for a version that cannot exist, so the server says so (a 404). */
function versionParam(raw: string | null): number | null {
  if (raw == null) return null;
  return /^\d+$/.test(raw) ? Number(raw) : 0;
}

function Commit({ commit }: { commit: string | null }) {
  return commit ? <code>{commit.slice(0, 12)}</code> : <span>commit not recorded</span>;
}

export function ComposedPlan({ taskId, title }: { taskId: string; title: string }) {
  const [params] = useSearchParams();
  const version = versionParam(params.get("version"));
  const plan = useComposedPlan(taskId, version);
  const data = plan.data;
  const text = data?.text ?? "";
  const body = useMemo(() => <Markdown text={text} />, [text]); // up to 1 MiB: once per version
  const count = data?.versions.length ?? 0;
  const shown = data ? data.versions[data.version - 1] : undefined;
  const latest = data != null && data.version === count;
  const asking = latest ? (data?.question_id ?? null) : null;

  return (
    <div className="plan-page composed-plan">
      <section aria-labelledby="plan-heading">
        <p className="small">
          <Link to={`/tasks/${taskId}`}>{title}</Link>
        </p>
        <h1 id="plan-heading">{data ? `Plan v${data.version}` : "Plan"}</h1>
        {plan.isPending && <CardSkeleton label="Loading the plan" />}
        {plan.isError && (
          <>
            <ErrorNotice error={plan.error} onRetry={() => void plan.refetch()} />
            {version != null && (
              <p>
                <Link className="read-plan" to={`/tasks/${taskId}/plan`}>
                  Read the latest version<span aria-hidden="true"> ›</span>
                </Link>
              </p>
            )}
          </>
        )}
        {data && shown && (
          <>
            <div className="plan-facts">
              <p className="plan-path">
                <code>{data.path}</code>
              </p>
              <p className="muted small row">
                <span>{`v${data.version} of ${count}`}</span>
                <span className={pillClass(shown.state)}>{stateLabel(shown, count)}</span>
                <Commit commit={data.commit} />
                <time dateTime={shown.saved_at} title={shown.saved_at}>
                  {ago(shown.saved_at)}
                </time>
              </p>
            </div>
            {!data.verified && (
              <Notice tone="warning" title="This copy does not match the recorded plan">
                Its bytes do not hash to the plan Core recorded at this commit. It is shown so you can inspect it.
              </Notice>
            )}
            {count > 1 && (
              <Fold title="Versions" summary={`${count} versions`} level={2} className="plan-versions">
                <ol className="plan-version-list" reversed>
                  {[...data.versions].reverse().map((v) => (
                    <li key={v.version}>
                      <Link
                        to={`/tasks/${taskId}/plan?version=${v.version}`}
                        aria-current={v.version === data.version ? "page" : undefined}
                      >
                        <strong>{`v${v.version}`}</strong>
                        <span className={pillClass(v.state)}>{stateLabel(v, count)}</span>
                        <span className="muted small">
                          <Commit commit={v.commit} /> · {ago(v.saved_at)}
                        </span>
                      </Link>
                    </li>
                  ))}
                </ol>
              </Fold>
            )}
            {body}
            {asking && <AskedPlan taskId={taskId} questionId={asking} />}
            {!latest && (
              <p>
                <Link className="read-plan" to={`/tasks/${taskId}/plan`}>
                  Read the latest version<span aria-hidden="true"> ›</span>
                </Link>
              </p>
            )}
          </>
        )}
      </section>
    </div>
  );
}

/** The pending plan question, below the text: Approve, Comment and Stop come
 * at the end of the read. Once answered, the plan's state is read again. */
function AskedPlan({ taskId, questionId }: { taskId: string; questionId: string }) {
  const question = useQuestion(questionId);
  const client = useQueryClient();
  const answered = question.data != null && question.data.status !== "pending";
  useEffect(() => {
    if (answered) void client.invalidateQueries({ queryKey: [...keys.task(taskId), "plan", "composed"] });
  }, [answered, client, taskId]);
  if (question.isPending) return <CardSkeleton label="Loading the question" />;
  if (!question.data) return <ErrorNotice error={question.error} onRetry={() => void question.refetch()} />;
  return <QuestionCard question={question.data} showRunLink={false} planLink={false} />;
}

/** The task page's small Plan card: path, state, how many versions, and the
 * way in. Hidden until there is a plan (a 404, or any failure: the page
 * itself says why). */
export function PlanCard({ taskId }: { taskId: string }) {
  const plan = useComposedPlan(taskId, null);
  const data = plan.data;
  if (!data) return null;
  const count = data.versions.length;
  const shown = data.versions[data.version - 1];
  return (
    <section className="card plan-card" aria-labelledby={`plan-card-${taskId}`}>
      <h2 id={`plan-card-${taskId}`} className="row">
        Plan
        {shown && <span className={pillClass(shown.state)}>{stateLabel(shown, count)}</span>}
      </h2>
      <p className="plan-path">
        <code>{data.path}</code>
        {count > 1 && <span className="muted small">{` · ${count} versions`}</span>}
      </p>
      <p>
        <Link className="read-plan" to={`/tasks/${taskId}/plan`}>
          Open the plan<span aria-hidden="true"> ›</span>
        </Link>
      </p>
    </section>
  );
}

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { ApiError, api, unwrap } from "../api/client";
import { keys, useOutput, useTask } from "../api/queries";
import type { Delivery, GitHubIssueLink, LinearLink, Output, TaskDetail } from "../api/types";
import { GitHubIssueBadge } from "../components/GitHubIssueBadge"; // P2b Task 10
import { LinearBadge } from "../components/LinearBadge"; // M4L Task 12
import { useAnswer } from "../components/QuestionCard";
import { Markdown } from "../lib/markdown";
import { ErrorNotice, plainError } from "../components/Notice";
import { CardSkeleton } from "../components/Skeleton";
import { useConfirm } from "../components/ConfirmDialog";
import { StickyActionBar } from "../components/StickyActionBar"; // P2e Task 4
import { Mockups } from "../components/Mockups"; // mockups Task 6

const MAX_FEEDBACK = 8000;

/** The latest plan version must be approved, changed or edited by the
 * operator (spec §9.2, §14.2), phone-first: the plan as text-only Markdown
 * and a sticky bottom bar while the plan gate is pending. Approve names the
 * version on screen; a newer one (409) shows a banner and approves nothing.
 * Edit saves a new version (it never approves); Approve then approves it. */
export function PlanPage() {
  const { taskId = "" } = useParams();
  const task = useTask(taskId);
  if (task.isPending) return <CardSkeleton />;
  // P2e final fix: a failed refetch keeps the plan on screen with a notice above it
  if (!task.data) return <ErrorNotice error={task.error} onRetry={() => void task.refetch()} />;
  const stale = task.isError && <ErrorNotice error={task.error} onRetry={() => void task.refetch()} />;
  const delivery = task.data.delivery;
  if (!delivery) {
    return (
      <section>
        <p className="muted">This task is not a delivery.</p>
        <Link to={`/tasks/${taskId}`}>Back to the task</Link>
      </section>
    );
  }
  return (
    <>
      {stale}
      <Plan
        taskId={taskId}
        title={task.data.title}
        delivery={delivery}
        linear={task.data.linear ?? null} // M4L Task 12
        githubIssue={task.data.github_issue ?? null} // P2b Task 10
      />
    </>
  );
}

/** A 409 from approving a replaced version: its message and the latest id. */
function staleOf(error: Error | null): { message: string; latest: string | null } | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const d = error.detail as { stale?: unknown; latest_plan_output_id?: unknown } | null;
  if (!d || typeof d !== "object" || d.stale !== true) return null;
  return {
    message: plainError(error),
    latest: typeof d.latest_plan_output_id === "string" ? d.latest_plan_output_id : null,
  };
}

function Plan({
  taskId,
  title,
  delivery,
  linear,
  githubIssue, // P2b Task 10
}: {
  taskId: string;
  title: string;
  delivery: Delivery;
  linear: LinearLink | null; // M4L Task 12
  githubIssue: GitHubIssueLink | null; // P2b Task 10
}) {
  const client = useQueryClient();
  const { confirm, dialog } = useConfirm();
  // The version on screen stays put when a newer one arrives: the banner says so.
  const [shownId, setShownId] = useState<string | null>(null);
  // P2e Task 4: the task page's "Request changes" opens here with ?changes=1
  const [search] = useSearchParams();
  const [sheet, setSheet] = useState<"none" | "changes" | "edit">(() =>
    search.get("changes") === "1" ? "changes" : "none",
  );
  const [feedback, setFeedback] = useState("");
  const [draft, setDraft] = useState("");
  const shown = shownId ?? delivery.latest_plan_id;
  const plan = useOutput(delivery.id, shown);
  const gate = delivery.questions.find(
    (q) => q.id === delivery.question_id && q.status === "pending" && q.body.gate === "plan",
  );
  const answer = useAnswer(gate?.id ?? "");
  const refresh = () => {
    void client.invalidateQueries({ queryKey: keys.task(taskId) });
    void client.invalidateQueries({ queryKey: keys.inbox });
  };
  const save = useMutation({
    mutationFn: (markdown: string) =>
      unwrap(
        api.PUT("/api/workflows/{wf_id}/plan", {
          params: { path: { wf_id: delivery.id } },
          body: { markdown },
        }),
      ),
    onSuccess: (saved: Output) => {
      client.setQueryData(keys.output(delivery.id, saved.id), saved);
      // The saved version is the latest now (the refetch confirms it).
      client.setQueryData<TaskDetail>(keys.task(taskId), (t) =>
        t?.delivery ? { ...t, delivery: { ...t.delivery, latest_plan_id: saved.id } } : t,
      );
      setShownId(saved.id);
      setSheet("none");
      answer.reset();
      refresh();
    },
  });
  const stale = staleOf(answer.error);
  const newer =
    stale !== null ||
    (delivery.latest_plan_id !== null && shown !== null && shown !== delivery.latest_plan_id);
  const latest = stale?.latest ?? delivery.latest_plan_id;
  const busy = answer.isPending || answer.isSuccess || save.isPending;
  const text = plan.data?.text ?? "";
  const send = (value: Record<string, unknown>) =>
    answer.mutate(value, { onSettled: refresh });
  const version = plan.data?.version;
  // mockups Task 6: the shown version's (an operator's edit shows its agent version's)
  const mockups = delivery.plans.find((p) => p.id === shown)?.mockups;

  return (
    <div className={`plan-page${gate ? " with-bar" : ""}`}>
      <section aria-labelledby="plan-heading">
        <p className="small">
          <Link to={`/tasks/${taskId}`}>{title}</Link>
        </p>
        <h1 id="plan-heading">{version != null ? `Plan v${version}` : "Plan"}</h1> {/* P2e Task 10: the page title */}
        {plan.data && (
          <p className="muted small">
            by {plan.data.author}
            {plan.data.id === delivery.approved_plan_id && " · Approved"}
            {" · "}
            <code>{plan.data.sha256.slice(0, 12)}</code>
          </p>
        )}
        {/* M4L Task 12: the changed/detached banner, without the ops. */}
        {linear && <LinearBadge link={linear} ops={false} />}
        {githubIssue && <GitHubIssueBadge link={githubIssue} ops={false} />} {/* P2b Task 10 */}
        {newer && (
          <div className="banner" role="status">
            {/* M4 final product: said once; the server's 409 text repeats it. */}
            <p>{stale ? "A newer version exists. Nothing was approved." : "A newer version exists."}</p>
            {latest && latest !== shown && (
              <button
                type="button"
                onClick={() => {
                  setShownId(latest);
                  answer.reset();
                }}
              >
                Show the latest version
              </button>
            )}
          </div>
        )}
        {!shown && <p className="muted">No plan yet.</p>}
        {plan.isPending && shown && <CardSkeleton label="Loading the plan" />}
        {plan.isError && <ErrorNotice error={plan.error} onRetry={() => void plan.refetch()} />}
        {plan.data && <Mockups mockups={mockups} />} {/* mockups Task 6 */}
        {plan.data && <Markdown text={text} />}
        {answer.isSuccess && <p role="status">Sent.</p>}
        {answer.error && !stale && <ErrorNotice error={answer.error} />}
        {save.error && <ErrorNotice error={save.error} />}
      </section>

      {gate && sheet === "changes" && (
        <section className="sheet" aria-label="Request changes">
          <label>
            What should change?
            <textarea
              rows={6}
              maxLength={MAX_FEEDBACK}
              value={feedback}
              onChange={(event) => setFeedback(event.target.value)}
            />
          </label>
          <div className="actions">
            <button
              type="button"
              className="primary"
              disabled={busy || feedback.trim() === ""}
              onClick={() => send({ action: "request_changes", feedback: feedback.trim() })}
            >
              Send
            </button>
            <button type="button" onClick={() => setSheet("none")}>
              Close
            </button>
          </div>
        </section>
      )}

      {gate && sheet === "edit" && (
        <section className="editor" aria-label="Edit the plan">
          <textarea
            aria-label="Plan Markdown"
            className="mono"
            value={draft}
            maxLength={200_000}
            onChange={(event) => setDraft(event.target.value)}
          />
          <div className="actions">
            <button
              type="button"
              className="primary"
              disabled={save.isPending || draft.trim() === ""}
              onClick={() => save.mutate(draft)}
            >
              Save
            </button>
            <button type="button" onClick={() => setSheet("none")}>
              Close
            </button>
          </div>
        </section>
      )}

      {gate && sheet === "none" && plan.data && (
        <StickyActionBar label="Plan decision"> {/* P2e Task 4 */}
          {dialog}
          <button
            type="button"
            className="primary"
            disabled={busy || !shown || newer}
            onClick={() => send({ action: "approve", plan_output_id: shown })}
          >
            Approve
          </button>
          <button type="button" disabled={busy} onClick={() => setSheet("changes")}>
            Request changes
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setDraft(text);
              setSheet("edit");
            }}
          >
            Edit
          </button>
          {/* M4 final product: the gate's cancel, after a confirmation. */}
          <button
            type="button"
            className="danger"
            disabled={busy}
            onClick={() => {
              void confirm({
                title: "Cancel this delivery?",
                consequence: "The task is cancelled and nothing is built.",
                confirmLabel: "Cancel delivery",
              }).then((ok) => {
                if (ok) send({ action: "cancel" });
              });
            }}
          >
            Cancel delivery
          </button>
        </StickyActionBar>
      )}
    </div>
  );
}

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router";
import { api, closeTaskPath, postKeepalive, unwrap } from "../api/client";
import { keys, useActivity, useStackReview, useTask } from "../api/queries";
import { pollMs, stepLabel } from "../lib/stack"; // M4b final fix 8
import type { Run } from "../api/types";
import { ActivityFeed } from "../components/ActivityFeed";
import { fullStamp, relativeTime } from "../lib/chatTime"; // repolish Task 7
import { pillOf, roleName, statusOf, statusOfTask } from "../lib/status"; // repolish Task 7, P2e Task 3
import { StatusPill } from "../components/StatusPill"; // P2e Task 3
import { LinearBadge } from "../components/LinearBadge"; // M4L Task 12
import { watchSummary } from "../components/PrWatchList"; // P2 Task 4
import { SavedPlan } from "../components/SavedPlan"; // keep-plans
import { TaskHealthCard } from "../components/TaskHealthCard"; // M4R Task 13
import { WorkflowTimeline } from "../components/WorkflowTimeline"; // M4 Task 19
import { useConfirm } from "../components/ConfirmDialog";
import { ErrorNotice } from "../components/Notice";
import { flushPendingUndo, withUndo } from "../lib/undo";
import { CardSkeleton, ListSkeleton } from "../components/Skeleton";

/** A task: its runs with the worker behind each, the newest run's activity,
 * and its phase/status history. A delivery (M4 Task 19) adds its timeline:
 * plan versions, builds, candidates with validation and review, the PR. A
 * manual task's page is unchanged. */
export function TaskDetail() {
  const { taskId = "" } = useParams();
  const client = useQueryClient();
  const task = useTask(taskId);
  const refresh = () => {
    void client.invalidateQueries({ queryKey: keys.task(taskId) });
    void client.invalidateQueries({ queryKey: keys.overview });
  };
  const queue = useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/tasks/{task_id}/queue", { params: { path: { task_id: taskId } } })),
    onSettled: refresh,
  });
  const close = useMutation({
    mutationFn: (status: "done" | "cancelled") =>
      unwrap(
        api.POST("/api/tasks/{task_id}/close", {
          params: { path: { task_id: taskId } },
          body: { status },
        }),
      ),
    onSettled: refresh,
  });
  const { confirm, dialog } = useConfirm();
  // P2e Task 2 fix round 1: while a deferred Done waits out its Undo window nothing
  // else may close or queue the task, and leaving the screen sends it at once.
  const [closing, setClosing] = useState(false);
  const closingNow = useRef(false);
  useEffect(() => () => flushPendingUndo(), []);
  const markDone = () => {
    if (closingNow.current) return;
    closingNow.current = true;
    setClosing(true);
    const reset = () => {
      closingNow.current = false;
      setClosing(false);
    };
    withUndo(
      "Marking this task done in 5 s",
      async (flushing) => {
        try {
          if (flushing) {
            await postKeepalive(closeTaskPath(taskId), { status: "done" });
            refresh(); // the tab may still be alive (hidden, not closed)
            reset();
          } else await close.mutateAsync("done");
        } catch (error) {
          reset();
          throw error;
        }
      },
      reset,
      { deferred: true, doneLabel: "Task marked done" },
    );
  };
  // M4 Task 19: a draft delivery is started (admission checks again), never
  // queued (the workflow owns it).
  const startDelivery = useMutation({
    mutationFn: () =>
      unwrap(
        api.POST("/api/tasks/{task_id}/start-delivery", {
          params: { path: { task_id: taskId } },
        }),
      ),
    onSettled: refresh,
  });
  // end M4 Task 19

  if (task.isPending) return <CardSkeleton />;
  if (task.isError) return <ErrorNotice error={task.error} onRetry={() => void task.refetch()} />;
  const t = task.data;
  const open = t.status !== "done" && t.status !== "cancelled";
  const busy = queue.isPending || close.isPending || startDelivery.isPending || closing;
  const error = queue.error ?? close.error;
  const newest = t.runs[0]; // the server lists runs newest first
  const delivery = t.delivery ?? null; // M4 Task 19

  return (
    <div className="panes two">
      <section aria-labelledby="task-heading">
        <h2 id="task-heading">{t.title}</h2>
        {/* repolish Task 7 (C29): ids, phase and branch live under Details */}
        <p className="muted">
          {t.repo} · <StatusPill status={statusOfTask(t)} /> {/* P2e Task 3 */}
        </p>
        <details className="task-details">
          <summary>Details</summary>
          <p className="muted small">
            task <code>{t.id}</code> · <span>phase {t.phase}</span>
            {t.branch && (
              <>
                {" · branch "}
                <code>{t.branch}</code>
              </>
            )}
          </p>
        </details>
        {/* end repolish Task 7 */}
        {/* M4L Task 12 */}
        {t.linear && <LinearBadge link={t.linear} />}
        {/* end M4L Task 12 */}
        {/* P2 Task 4: the PR watch, one line */}
        {t.pr_watch && (
          <p className="pr-watch-card muted small">
            Watching{" "}
            <a href={t.pr_watch.url} target="_blank" rel="noreferrer">
              {t.pr_watch.slug}#{t.pr_watch.number}
            </a>
            : {watchSummary(t.pr_watch)}
          </p>
        )}
        {/* end P2 Task 4 */}
        {t.body && <pre className="input">{t.body}</pre>}
        <div className="actions">
          {/* M4 Task 19 */}
          {delivery?.status === "draft" && (
            <button
              type="button"
              className="primary"
              disabled={busy}
              onClick={() => startDelivery.mutate()}
            >
              Start delivery
            </button>
          )}
          {/* end M4 Task 19 */}
          {/* M4b Task 16: a stack review's task belongs to its review page
              (started there, never queued; it has no delivery timeline). */}
          {t.stack_review_id && (
            <Link className="button" to={`/stack-reviews/${t.stack_review_id}`}>
              Open stack review
            </Link>
          )}
          {/* end M4b Task 16 */}
          {t.status === "draft" && !delivery && !t.stack_review_id && (
            <button
              type="button"
              className="primary"
              disabled={busy}
              onClick={() => queue.mutate()}
            >
              Queue
            </button>
          )}
          {open && (
            <>
              {dialog}
              <button
                type="button"
                disabled={busy}
                onClick={markDone}
              >
                Done
              </button>
              <button
                type="button"
                className="danger"
                disabled={busy}
                onClick={() => {
                  void confirm({
                    title: "Cancel this task?",
                    consequence: "Its runs stop and its workspace is released. This cannot be undone.",
                    confirmLabel: "Cancel task",
                  }).then((ok) => {
                    if (ok) close.mutate("cancelled");
                  });
                }}
              >
                Cancel task
              </button>
            </>
          )}
        </div>
        {error && <ErrorNotice error={error} />}
        {/* M4 Task 19: an admission refusal shows its reason and its fix. */}
        {startDelivery.error && <ErrorNotice error={startDelivery.error} />}
        {/* M4R Task 13: usage against the caps, stalls, hook runs. */}
        <TaskHealthCard taskId={t.id} />
        {/* end M4R Task 13 */}
        <SavedPlan taskId={t.id} /> {/* keep-plans */}
        {/* P1 Task 10 */}
        <p>
          <Link to={`/tasks/${t.id}/report`}>Work report</Link>
        </p>
        {/* end P1 Task 10 */}
        {delivery && <WorkflowTimeline task={t} delivery={delivery} />}
        {/* M4b final fix 8: a stack task's steps and its running review. */}
        {t.stack_review_id && <StackSteps reviewId={t.stack_review_id} />}
        {/* end M4 Task 19 */}
        <h3 id="runs-heading">Runs</h3>
        {t.runs.length === 0 && <p className="muted">No runs yet.</p>}
        <ul className="runs" aria-labelledby="runs-heading">
          {t.runs.map((run) => (
            <li key={run.id}>
              <div className="row">
                <Link to={`/runs/${run.id}`}>{roleName(run.role)}</Link> {/* repolish Task 7 (C29) */}
                <span className="muted small" title={fullStamp(run.created_at)}>
                  {relativeTime(run.created_at)}
                </span>
                <StatusPill status={pillOf(statusOf(run))} /> {/* P2e Task 3 */}
              </div>
              <details className="run-worker">
                <summary className="small">Details</summary>
                <p className="muted small">
                  run <code>{run.id}</code> · {worker(run)}
                </p>
              </details>
            </li>
          ))}
        </ul>
        {newest && <NewestActivity run={newest} />}
      </section>
      <section aria-labelledby="timeline-heading">
        <h2 id="timeline-heading">Timeline</h2>
        {t.events.length === 0 && <p className="muted">No events yet.</p>}
        {/* M4 final product: a long delivery's timeline keeps its newest events. */}
        {delivery?.events_truncated && (
          <p className="muted small">Showing the newest {t.events.length} events; older ones are not shown.</p>
        )}
        {/* repolish Task 7 (C29, fix round 1): the newest error in words; the kinds stay in Details */}
        {newestError(t.events) && <p role="alert">{newestError(t.events)}</p>}
        {/* repolish Task 7 (C29): event kinds are Details, not primary text */}
        <details className="event-log">
          <summary>Details</summary>
          <ol className="feed">
            {t.events.map((event, i) => (
              // Task events have no id in this payload; the list only grows.
              <li key={i}>
                <time>{String(event.at).slice(0, 19).replace("T", " ")}</time>
                <code>{describeTaskEvent(event)}</code>
              </li>
            ))}
          </ol>
        </details>
        {/* end repolish Task 7 */}
      </section>
    </div>
  );
}

// repolish Task 7 (fix round 1): a failed start's reason is primary text.
function newestError(events: Record<string, unknown>[]): string | null {
  for (let i = events.length - 1; i >= 0; i--) {
    const e = events[i]!;
    if (!e.error) continue;
    const text = String(e.error);
    return e.kind === "task.start_failed" ? `Couldn't start this task: ${text}` : `Last error: ${text}`;
  }
  return null;
}
// end repolish Task 7

/** Who did the work: role, runtime, account and branch. */
function worker(run: Run): string {
  return [run.role, run.runtime, run.account ?? "no account", run.branch && `branch ${run.branch}`]
    .filter(Boolean)
    .join(" · ");
}

function describeTaskEvent(event: Record<string, unknown>): string {
  let line = String(event.kind);
  if (event.status) line += ` → ${String(event.status)}`;
  if (event.phase) line += ` (phase ${String(event.phase)})`;
  if (event.error) line += `: ${String(event.error)}`;
  return line;
}

// M4b final fix 8: the step timeline of a stack review's task (its review's
// latest snapshot: one step per PR, then the whole stack), polled while it
// runs and refreshed by live workflow events, plus the running run's live
// activity.
function StackSteps({ reviewId }: { reviewId: string }) {
  const review = useStackReview(reviewId, undefined, pollMs);
  const s = review.data?.snapshot;
  if (review.isError) return <ErrorNotice error={review.error} onRetry={() => void review.refetch()} />;
  if (!s) return null;
  const steps = [
    ...s.prs.map((p) => ({ key: `pr${p.number}`, label: `PR #${p.number}`, state: p.step_state })),
    ...(s.combined ? [{ key: "stack", label: "Whole stack", state: s.combined.step_state }] : []),
  ];
  return (
    <>
      <h3 id="stack-steps-heading">Stack review steps</h3>
      <ol className="feed" aria-label="Stack review steps">
        {steps.map((step) => (
          <li key={step.key}>
            <span>{step.label}</span> <span className={`badge step-${step.state ?? "none"}`}>{stepLabel(step.state)}</span>
          </li>
        ))}
      </ol>
      {s.run_id && <RunningReview runId={s.run_id} />}
    </>
  );
}

function RunningReview({ runId }: { runId: string }) {
  const activity = useActivity(runId);
  return (
    <>
      <h3>Running review</h3>
      <p className="small">
        <Link to={`/runs/${runId}`}>Open run</Link>
      </p>
      {activity.isPending && <ListSkeleton rows={3} />}
      {activity.isError && <ErrorNotice error={activity.error} onRetry={() => void activity.refetch()} />}
      {activity.data && <ActivityFeed events={activity.data.events} />}
    </>
  );
}
// end M4b final fix 8

function NewestActivity({ run }: { run: Run }) {
  const activity = useActivity(run.id);
  return (
    <>
      <h3>Latest activity</h3>
      {activity.isPending && <ListSkeleton rows={3} />}
      {activity.isError && <ErrorNotice error={activity.error} onRetry={() => void activity.refetch()} />}
      {activity.data && <ActivityFeed events={activity.data.events} />}
    </>
  );
}

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useRef, useState } from "react";
import { Link, useParams } from "react-router";
import { api, closeTaskPath, postKeepalive, unwrap } from "../api/client";
import { keys, useActivity, useStackReview, useTask } from "../api/queries";
import { pollMs } from "../lib/stack"; // M4b final fix 8
import type { Run, Stage, TaskDetail as Task } from "../api/types";
import { fullStamp, relativeTime } from "../lib/chatTime"; // repolish Task 7
import { pillOf, roleName, sentenceOfTask, statusOf, statusOfTask } from "../lib/status"; // repolish Task 7, P2e Task 3
import { StatusPill } from "../components/StatusPill"; // P2e Task 3
import { GitHubIssueBadge } from "../components/GitHubIssueBadge"; // P2b Task 10
import { LinearBadge } from "../components/LinearBadge"; // M4L Task 12
import { SavedPlan } from "../components/SavedPlan"; // keep-plans
import { LivePlan } from "../components/LivePlan"; // Plan docs PR
import { TaskHealthCard } from "../components/TaskHealthCard"; // M4R Task 13
import { WorkflowTimeline } from "../components/WorkflowTimeline"; // M4 Task 19
import { useConfirm } from "../components/ConfirmDialog";
import { ErrorNotice, Notice } from "../components/Notice";
import { useUndoScope, withUndo } from "../lib/undo";
import { CardSkeleton, ListSkeleton } from "../components/Skeleton";
// P2e Task 4: the task page (UI review U4, U10, U11; §3.6–3.7)
import { useIsDesktop } from "../components/AppShell";
import { DeliveryStages } from "../components/DeliveryStages";
import { DetailsButton, DetailsPanel } from "../components/DetailsPanel";
import { NamedIcon } from "../components/icons";
import { NextActionButton, PageHeader } from "../components/PageHeader";
import { ACCOUNTS_HREF } from "../components/TaskRow"; // P2e Task 5
import { PlanGateActions, planGateOf } from "../components/PlanGateActions";
import { QuestionCard } from "../components/QuestionCard";
import { Fold, StageCard } from "../components/StageCard";
import { StageStepper } from "../components/StageStepper";
import { StickyActionBar } from "../components/StickyActionBar";
import { Timeline } from "../components/Timeline";
import { HelperOfLine, HelpersList } from "../components/HelpersList"; // P2c Task 7
import { NotebookPanel } from "../components/NotebookPanel"; // 031 Task 10
// Pair Task 16: the shared card heads the page; opening the page is a look
import { useAckOnOpen, useTaskCard } from "../api/queries";
import { TaskCard, type CardHandlers } from "../components/TaskCard";
import { useAnswer } from "../components/QuestionCard";
// end Pair Task 16

/** A task: a header that says where it is and what to do next (one sentence,
 * one action), its pipeline as a stepper and one card per stage (the current
 * one open), its activity, and a Details panel (a right column on a desktop,
 * a bottom sheet on a phone) holding the engineer data: ids, branch,
 * accounts, executor, health, Linear, the report, every step and the raw log,
 * and Done / Cancel. The brief (issue or Linear text) is plain text. */
export function TaskDetail() {
  const { taskId = "" } = useParams();
  const client = useQueryClient();
  const task = useTask(taskId);
  const desktop = useIsDesktop();
  const [detailsOpen, setDetailsOpen] = useState(false);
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
  const own = useUndoScope(); // P2e final fix: unmounting sends this page's Done only
  const markDone = () => {
    if (closingNow.current) return;
    closingNow.current = true;
    setClosing(true);
    setDetailsOpen(false); // P2e Task 4: the Undo toast must be reachable
    const reset = () => {
      closingNow.current = false;
      setClosing(false);
    };
    own(withUndo(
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
    ));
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
  // Pair Task 16: the card, the ack, and the card's Approve and Start here
  const card = useTaskCard(taskId);
  useAckOnOpen(taskId);
  const gateId = planGateOf(task.data?.delivery ?? null)?.id ?? "";
  const approveGate = useAnswer(gateId);
  // end Pair Task 16

  if (task.isPending) return <CardSkeleton />;
  // P2e final fix: a failed refetch keeps the task on screen with a notice above it
  if (!task.data) return <ErrorNotice error={task.error} onRetry={() => void task.refetch()} />;
  const t = task.data;
  const open = t.status !== "done" && t.status !== "cancelled";
  const busy = queue.isPending || close.isPending || startDelivery.isPending || closing;
  const error = queue.error ?? close.error;
  const delivery = t.delivery ?? null; // M4 Task 19
  const stage = t.stage ?? null;
  const gate = planGateOf(delivery);
  const phoneGate = !desktop && gate && delivery;
  const pending = (delivery?.questions ?? []).filter((q) => q.status === "pending" && q !== gate);
  const lastError = newestError(t.events);

  // The one primary action: the server's next action; a draft's start; a stack's page.
  let primary: ReactNode = <NextActionButton action={t.next_action} />;
  if (!t.next_action || t.next_action.kind === "none") {
    if (delivery?.status === "draft") {
      primary = (
        <button type="button" className="primary" disabled={busy} onClick={() => startDelivery.mutate()}>
          Start delivery
        </button>
      );
    } else if (t.stack_review_id) {
      primary = (
        <Link className="button primary" to={`/stack-reviews/${t.stack_review_id}`}>
          Open stack review
        </Link>
      );
    } else if (t.status === "draft" && !delivery) {
      primary = (
        <button type="button" className="primary" disabled={busy} onClick={() => queue.mutate()}>
          Queue
        </button>
      );
    } else if (t.stage?.reason === "capacity") {
      // P2e Task 5 (Ruling R6): waiting for a free account points at the accounts
      primary = (
        <Link className="button primary" to={ACCOUNTS_HREF}>
          See accounts
        </Link>
      );
    } else primary = null;
  }

  // Pair Task 16: Approve answers the plan this page shows (its version, so a
  // newer plan is never approved unseen); Start starts the draft its way.
  const handlers: CardHandlers = {};
  if (gate && delivery?.latest_plan_id) {
    handlers.approve = () =>
      approveGate.mutate(
        { action: "approve", plan_output_id: delivery.latest_plan_id },
        { onSettled: refresh },
      );
  }
  if (delivery?.status === "draft") handlers.start = () => startDelivery.mutate();
  else if (t.status === "draft" && !delivery) handlers.start = () => queue.mutate();
  const header = card.data && !t.stack_review_id && (
    <TaskCard card={card.data} variant="header" handlers={handlers} />
  );
  // end Pair Task 16

  return (
    <div className={`task-page${phoneGate ? " with-bar" : ""}`}>
      <div className="task-main">
        <PageHeader
          back={{ to: "/tasks", label: "Tasks" }} // P2e Task 5: the Tasks list exists now
          title={t.title}
          pill={statusOfTask(t)}
          meta={t.repo}
          sentence={sentenceOfTask(t)}
          action={primary}
          tools={!desktop && <DetailsButton onClick={() => setDetailsOpen(true)} />}
        />
        {header /* Pair Task 16 */}
        {approveGate.error && <ErrorNotice error={approveGate.error} />}
        {task.isError && <ErrorNotice error={task.error} onRetry={() => void task.refetch()} />}
        {/* P2c Task 7: whose helper this task is */}
        {t.helper_of && <HelperOfLine of={t.helper_of} />}
        {lastError && <Notice tone="error">{lastError}</Notice>}
        {error && <ErrorNotice error={error} />}
        {/* M4 Task 19: an admission refusal shows its reason and its fix. */}
        {startDelivery.error && <ErrorNotice error={startDelivery.error} />}
        {stage && <StageStepper stage={stage} />}
        {pending.map((q) => (
          <QuestionCard key={q.id} question={q} showRunLink />
        ))}
        {delivery && stage?.kind === "delivery" && (
          <DeliveryStages task={t} delivery={delivery} stage={stage} phone={!desktop} />
        )}
        {!delivery && stage?.kind === "manual" && <ManualStage task={t} stage={stage} />}
        {t.stack_review_id && stage?.kind === "stack" && <StackStages task={t} stage={stage} />}
        {t.body && (
          <Fold title="Brief" open={!delivery} className="card brief">
            {/* The issue or Linear brief is plain text: never Markdown or HTML. */}
            <p className="brief-text">{t.body}</p>
          </Fold>
        )}
        {/* P2c Task 7: the helpers this task asked for */}
        <HelpersList helpers={t.helpers ?? []} />
        {/* 031 Task 10: a composed task's notebook, read-only */}
        {t.workflow === "composed" && <NotebookPanel taskId={t.id} />}
        <Activity task={t} />
      </div>
      <DetailsPanel desktop={desktop} open={detailsOpen} onOpenChange={setDetailsOpen}>
        <TaskFacts task={t} />
        {/* M4L Task 12 */}
        {t.linear && <LinearBadge link={t.linear} />}
        {/* end M4L Task 12 */}
        {/* P2b Task 10 */}
        {t.github_issue && <GitHubIssueBadge link={t.github_issue} />}
        {/* end P2b Task 10 */}
        {/* P1 Task 10 */}
        <p>
          <Link to={`/tasks/${t.id}/report`}>Work report ›</Link>
        </p>
        {/* end P1 Task 10 */}
        {/* M4R Task 13: usage against the caps, stalls, hook runs. */}
        <TaskHealthCard taskId={t.id} />
        {delivery || t.stack_review_id ? <RunList runs={t.runs} /> : <Workers runs={t.runs} />}
        {/* the delivery: its cycle, branch, executor and graph (folded), every step (folded) */}
        {delivery && <WorkflowTimeline task={t} delivery={delivery} inDetails />}
        <EventLog task={t} />
        {open && (
          <div className="actions details-actions">
            {dialog}
            <button type="button" disabled={busy} onClick={markDone}>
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
                  if (ok) {
                    setDetailsOpen(false);
                    close.mutate("cancelled");
                  }
                });
              }}
            >
              Cancel task
            </button>
          </div>
        )}
      </DetailsPanel>
      {phoneGate && (
        <StickyActionBar label="Plan decision">
          <PlanGateActions taskId={t.id} delivery={delivery} />
        </StickyActionBar>
      )}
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

// --- Details ------------------------------------------------------------------------

/** Repo, branch (with a copy button), ids, accounts. */
function TaskFacts({ task }: { task: Task }) {
  const accounts = [...new Set(task.runs.map((r) => r.account).filter(Boolean))];
  const branch = task.delivery?.branch ?? task.branch;
  return (
    <dl className="facts">
      <div>
        <dt>Repo</dt>
        <dd>{task.delivery?.repo_slug ?? task.repo}</dd>
      </div>
      {branch && (
        <div>
          <dt>Branch</dt>
          <dd className="fact-copy">
            <code>{branch}</code>
            <CopyButton text={branch} label="Copy branch name" />
          </dd>
        </div>
      )}
      <div>
        <dt>Task</dt>
        <dd>
          <code>{task.id}</code>
        </dd>
      </div>
      {task.delivery && (
        <div>
          <dt>Delivery</dt>
          <dd>
            <code>{task.delivery.id}</code>
          </dd>
        </div>
      )}
      <div>
        <dt>Accounts</dt>
        <dd>{accounts.length ? accounts.join(", ") : "none yet"}</dd>
      </div>
      <div>
        <dt>Created</dt>
        <dd title={fullStamp(task.created_at)}>{relativeTime(task.created_at)}</dd>
      </div>
    </dl>
  );
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      className="icon-button"
      aria-label={copied ? "Copied" : label}
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(
          () => setCopied(true),
          () => setCopied(false),
        );
      }}
    >
      <NamedIcon name={copied ? "check" : "copy"} size={16} />
    </button>
  );
}

function RunList({ runs }: { runs: Run[] }) {
  return (
    <>
      <h3 id="runs-heading">Runs</h3>
      {runs.length === 0 && <p className="muted">No runs yet.</p>}
      <ul className="runs" aria-labelledby="runs-heading">
        {runs.map((run) => (
          <li key={run.id}>
            <div className="row">
              <Link to={`/runs/${run.id}`}>{roleName(run.role)}</Link> {/* repolish Task 7 (C29) */}
              <span className="muted small" title={fullStamp(run.created_at)}>
                {relativeTime(run.created_at)}
              </span>
              <StatusPill status={pillOf(statusOf(run))} /> {/* P2e Task 3 */}
            </div>
            <p className="muted small run-worker">
              run <code>{run.id}</code> · {worker(run)}
            </p>
          </li>
        ))}
      </ul>
    </>
  );
}

/** A manual task's runs are in its stage card; who ran each is engineer data. */
function Workers({ runs }: { runs: Run[] }) {
  if (runs.length === 0) return null;
  return (
    <>
      <h3 id="workers-heading">Who ran it</h3>
      <ul className="workers small" aria-labelledby="workers-heading">
        {runs.map((run) => (
          <li key={run.id} className="muted">
            {roleName(run.role)}: {worker(run)} · run <code>{run.id}</code>
          </li>
        ))}
      </ul>
    </>
  );
}

function EventLog({ task }: { task: Task }) {
  return (
    <Fold title="Event log" level={3} className="event-log">
      {task.events.length === 0 && <p className="muted">No events yet.</p>}
      {/* M4 final product: a long delivery's timeline keeps its newest events. */}
      {task.delivery?.events_truncated && (
        <p className="muted small">Showing the newest {task.events.length} events; older ones are not shown.</p>
      )}
      <ol className="feed">
        {task.events.map((event, i) => (
          // Task events have no id in this payload; the list only grows.
          <li key={i}>
            <time>{String(event.at).slice(0, 19).replace("T", " ")}</time>
            <code>{describeTaskEvent(event)}</code>
          </li>
        ))}
      </ol>
    </Fold>
  );
}

// --- Main column ------------------------------------------------------------------

/** A manual task's one stage: its runs, and the plan a plan-mode run saved. */
function ManualStage({ task, stage }: { task: Task; stage: Stage }) {
  const key = Object.keys(stage.states)[0] ?? "build";
  const state = stage.states[key] ?? "waiting";
  const newest = task.runs[0];
  const summary = newest ? `${roleName(newest.role)} · ${pillOf(statusOf(newest)).word}` : "no runs yet";
  return (
    <div className="stage-cards">
      <StageCard stage={key} state={state} summary={summary} open>
        {task.runs.length === 0 && <p className="muted">No runs yet.</p>}
        <ul className="runs" aria-label="Runs">
          {task.runs.map((run) => (
            <li key={run.id}>
              <div className="row">
                <Link to={`/runs/${run.id}`}>{roleName(run.role)}</Link>
                <span className="muted small" title={fullStamp(run.created_at)}>
                  {relativeTime(run.created_at)}
                </span>
                <StatusPill status={pillOf(statusOf(run))} />
              </div>
            </li>
          ))}
        </ul>
        <LivePlan task={task} /> {/* Plan docs PR */}
        <SavedPlan taskId={task.id} /> {/* keep-plans */}
      </StageCard>
    </div>
  );
}

/** A stack review's stages: one per PR, then the whole stack (M4b final fix 8). */
function StackStages({ task, stage }: { task: Task; stage: Stage }) {
  const words: Record<string, string> = { done: "reviewed", current: "reviewing", waiting: "waiting", failed: "failed", skipped: "skipped" };
  return (
    <div className="stage-cards">
      {Object.entries(stage.states).map(([key, state]) => (
        <StageCard key={`${key}-${stage.current === key}`} stage={key} state={state} summary={words[state] ?? state} open={stage.current === key}>
          <p>
            <Link to={`/stack-reviews/${task.stack_review_id}`}>Open stack review ›</Link>
          </p>
        </StageCard>
      ))}
    </div>
  );
}

/** The newest run's activity, grouped (a stack task: its running review, polled). */
function Activity({ task }: { task: Task }) {
  const review = useStackReview(task.stack_review_id ?? "", undefined, pollMs);
  const runId = task.stack_review_id ? review.data?.snapshot?.run_id : task.runs[0]?.id;
  const live = task.runs.find((r) => r.id === runId);
  return (
    <section className="activity" aria-labelledby="activity-heading">
      <h2 id="activity-heading">Activity</h2>
      {runId ? (
        <RunActivity runId={runId} live={!!live && statusOf(live) === "working"} />
      ) : (
        <p className="muted">Nothing has run yet.</p>
      )}
    </section>
  );
}

function RunActivity({ runId, live }: { runId: string; live: boolean }) {
  const activity = useActivity(runId);
  return (
    <>
      <p className="small">
        <Link to={`/runs/${runId}`}>Open run ›</Link>
      </p>
      {activity.isPending && <ListSkeleton rows={3} />}
      {activity.isError && <ErrorNotice error={activity.error} onRetry={() => void activity.refetch()} />}
      {activity.data && <Timeline events={activity.data.events} live={live} label="Activity" />}
    </>
  );
}

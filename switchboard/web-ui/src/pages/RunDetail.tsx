import { useMutation, useQueryClient } from "@tanstack/react-query";
import { memo, useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router";
import { ApiError, api, unwrap } from "../api/client";
import { keys, useActivity, useFiles, useInbox, useLivePlan, useRun, useTask } from "../api/queries"; // Plan docs PR: useLivePlan
import type { ActivityPage, ApiEvent, Question } from "../api/types";
import type { RunHeartbeat } from "../api/types"; // M4R Task 13
import { EffectiveSetup } from "../components/EffectiveSetup";
import { QuestionCard, answerErrorMessage, questionLabel } from "../components/QuestionCard";
// repolish Task 11
import { FilesSummary } from "../components/FilesSummary";
import { LivePlanText } from "../components/LivePlan"; // Plan docs PR
import { PlanChecklist } from "../components/PlanChecklist";
import { StatusRing } from "../components/StatusRing";
import { Timeline } from "../components/Timeline";
import { roleName, statusOf } from "../lib/status";
import { ErrorNotice, plainError } from "../components/Notice";
import { CardSkeleton, ListSkeleton, Skeleton } from "../components/Skeleton";
import { DecisionDock, DockedNote } from "../components/DecisionDock"; // P2e Task 6
import { dockOf } from "../lib/decisions"; // P2e Task 6
import { useConfirm } from "../components/ConfirmDialog";
// 083 T6: the task's stepper and the one live line
import { Button, EmptyState, Stepper } from "../components/ui";
import { LiveLine } from "../components/LiveLine";
import { pipelineSteps } from "../lib/pipeline";
// end 083 T6

/** Typing in the composer re-renders the page, never the timeline. */
const WorkTimeline = memo(Timeline);

type SentenceRun = {
  status: string;
  role: string;
  created_at: string;
  last_activity_at: string;
  pending_question_id?: string | null;
  heartbeat?: { minutes_since_output?: number | null } | null;
};

function minutesSince(at: string, now: number): number {
  const t = Date.parse(at);
  return Number.isNaN(t) ? 0 : Math.max(0, Math.floor((now - t) / 60_000));
}

function ago(at: string, now: number): string {
  const n = minutesSince(at, now);
  return n < 1 ? "just now" : `${n} min ago`;
}

/** The run's headline, one sentence by status (spec: run page). `latest` is
 * the newest non-hidden step's text, or null before the first. */
export function statusSentence(run: SentenceRun, latest: string | null, now: number): string {
  const who = roleName(run.role);
  const started = `Started ${ago(run.created_at, now)}.`;
  switch (statusOf(run)) {
    case "needs_you":
      return `${who} needs you.`;
    case "quiet":
      return `${who} has been quiet for ${run.heartbeat?.minutes_since_output ?? 0} min.`;
    case "stuck":
      return `${who} stopped after an error.`;
    case "done":
      return `${who} finished ${ago(run.last_activity_at, now)}.`;
    case "starting":
    case "working": {
      const t = latest?.trim();
      if (!t) return `${who} is starting. ${started}`;
      return `${who} — ${t}${/[.!?…]$/.test(t) ? "" : "."} ${started}`;
    }
    default:
      return `${who} finished its turn ${ago(run.last_activity_at, now)}.`;
  }
}

/** The clock for "N min ago": re-read every minute. */
function useNow(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 60_000);
    return () => clearInterval(id);
  }, []);
  return now;
}
// end repolish Task 11

type Mode = "queue" | "interrupt";

/** Older activity pages, valid only next to the newest page they were paged
 * from (`anchor` = that page's `next_before`). */
interface Older {
  anchor: number;
  events: ApiEvent[];
  cursor: number | null;
}

function reason(error: Error): string {
  return error instanceof ApiError ? plainError(error) : "network error";
}

/** Events by id, oldest first: a page and a live event may overlap. */
function merge(...lists: ApiEvent[][]): ApiEvent[] {
  const byId = new Map<number, ApiEvent>();
  for (const list of lists) for (const e of list) byId.set(e.id, e);
  return [...byId.values()].sort((a, b) => a.id - b.id);
}

/** After the newest page was replaced (refetch, or trimmed by live events):
 * keep the older lines when they still join up with it — the old newest page
 * folds into them — and drop them only on a real gap (they can be reloaded). */
function rebase(older: Older, previous: ApiEvent[], page: ActivityPage | undefined): Older | null {
  // No cursor: the newest page reaches back to the run's first event.
  if (!page || page.next_before == null) return null;
  const oldest = page.events[0]?.id;
  const known = merge(older.events, previous);
  const newestKnown = known.at(-1)?.id;
  if (oldest === undefined || newestKnown === undefined || oldest > newestKnown) return null;
  return {
    anchor: page.next_before,
    events: known.filter((e) => e.id < oldest),
    cursor: older.cursor,
  };
}

/** One run: live activity, its pending question, steering, files changed. */
export function RunDetail() {
  const { runId = "" } = useParams();
  // A new run starts with fresh paging, selection and draft.
  return <RunView key={runId} runId={runId} />;
}

function RunView({ runId }: { runId: string }) {
  const client = useQueryClient();
  const run = useRun(runId);
  const task = useTask(run.data?.task_id ?? "");
  const activity = useActivity(runId);
  const files = useFiles(runId);
  // Plan docs PR: a plan-mode run's Result is its plan, not "No changes yet".
  const planMode = task.data?.mode === "plan" && task.data.status !== "done" && task.data.status !== "cancelled";
  const livePlan = useLivePlan(task.data?.id ?? "", planMode);
  // end Plan docs PR
  const inbox = useInbox();
  const [older, setOlder] = useState<Older | null>(null);
  const [text, setText] = useState("");
  const [steerError, setSteerError] = useState<string | null>(null);
  const [sent, setSent] = useState<string | null>(null);
  const [selectedQuestion, setSelectedQuestion] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // The newest page is replaced on a refetch (reconnect reset, window focus)
  // and trimmed by live events; older pages must still join up with it.
  const headCursor = activity.data?.next_before ?? null;
  const head = useRef(headCursor);
  useEffect(() => {
    head.current = headCursor;
  });
  const [seenPage, setSeenPage] = useState(activity.data);
  const [drops, setDrops] = useState(0);
  if (activity.data !== seenPage) {
    setSeenPage(activity.data);
    if (older && older.anchor !== headCursor) {
      const rebased = rebase(older, seenPage?.events ?? [], activity.data);
      setOlder(rebased);
      if (!rebased) setDrops((n) => n + 1);
    }
  }

  // The pending question is never pre-selected: `a`/`d` answer it only after
  // the user clicked it, and a replacement question starts unselected.
  // P2e Task 6: the run's open questions, oldest first; the oldest docks above the steer box.
  const open = inbox.data?.questions.filter((q) => q.run_id === runId && q.status === "pending") ?? [];
  const dock = dockOf(open.map((q) => ({ key: q.id, at: q.created_at, open: true })));
  const pending = open.find((q) => q.id === dock.current?.key);
  // end P2e Task 6
  if (selectedQuestion && selectedQuestion !== pending?.id) setSelectedQuestion(null);

  const refresh = () => {
    void client.invalidateQueries({ queryKey: keys.run(runId) });
    void client.invalidateQueries({ queryKey: keys.overview });
    void client.invalidateQueries({ queryKey: keys.inbox });
  };
  const start = () => {
    setSteerError(null);
    setSent(null);
  };
  const send = useMutation({
    mutationFn: ({ message, mode }: { message: string; mode: Mode }) =>
      unwrap(
        api.POST("/api/runs/{run_id}/send", {
          params: { path: { run_id: runId } },
          body: { text: message, mode },
        }),
      ),
    onMutate: start,
    onSuccess: (result, { message }) => {
      // Only clear what was sent: the user may have kept typing.
      setText((current) => (current === message ? "" : current));
      setSent(result.status === "queued" ? "Queued for the agent." : "Sent.");
    },
    onError: (error: Error) => setSteerError(`Not sent: ${reason(error)}`),
    onSettled: refresh,
  });
  const interrupt = useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/runs/{run_id}/interrupt", { params: { path: { run_id: runId } } })),
    onMutate: start,
    onError: (error: Error) => setSteerError(`Interrupt failed: ${reason(error)}`),
    onSettled: refresh,
  });
  const stop = useMutation({
    mutationFn: () =>
      unwrap(api.POST("/api/runs/{run_id}/stop", { params: { path: { run_id: runId } } })),
    onMutate: start,
    onError: (error: Error) => setSteerError(`Stop failed: ${reason(error)}`),
    onSettled: refresh,
  });
  const loadOlder = useMutation({
    mutationFn: ({ before }: { before: number; anchor: number }) =>
      unwrap(
        api.GET("/api/runs/{run_id}/activity", {
          params: { path: { run_id: runId }, query: { before, limit: 100 } },
        }),
      ),
    onSuccess: (page, { anchor }) =>
      setOlder((prev) => {
        if (anchor !== head.current) return prev; // the newest page moved meanwhile
        const kept = prev?.anchor === anchor ? prev.events : [];
        return { anchor, events: merge(page.events, kept), cursor: page.next_before ?? null };
      }),
  });

  // An error about older pages that are gone no longer means anything.
  const resetOlder = loadOlder.reset;
  useEffect(() => {
    if (drops) resetOlder();
  }, [drops, resetOlder]);

  // Merged only when the pages change: not on every keystroke or refetch.
  const events = useMemo(
    () => merge(older?.events ?? [], activity.data?.events ?? []),
    [older, activity.data],
  );

  const onAnswerError = (question: Question, error: Error) => {
    if (error instanceof ApiError && error.status === 409) {
      setNotice(`${questionLabel(question)}: ${answerErrorMessage(error)}`);
    }
  };

  // repolish Task 11: the newest step that is not routine noise.
  const latest = useMemo(() => {
    for (let i = events.length - 1; i >= 0; i--) {
      const step = events[i]!.step;
      if (step && step.kind !== "hidden" && step.text) return step.text;
    }
    return null;
  }, [events]);
  const now = useNow();
  const more = useRef<HTMLDetailsElement>(null);
  const { confirm: confirmStop, dialog: stopDialog } = useConfirm();
  // end repolish Task 11

  if (run.isPending) return <CardSkeleton />;
  // P2e final fix: a failed refetch keeps the run on screen with a notice above it
  // 083 T6: a run that never loaded says so, with one next action
  if (!run.data)
    return (
      <div role="alert" /* 083 T6 fix: the error is announced, as the notice was */>
        <EmptyState
          size="page"
          title="Couldn't load this run"
          body={plainError(run.error)}
          action={<Button onClick={() => void run.refetch()}>Retry</Button>}
        />
      </div>
    );
  const r = run.data;
  const closed = r.status === "done" || r.status === "stopped";
  const busy = send.isPending || interrupt.isPending || stop.isPending;
  const cursor = older ? older.cursor : headCursor;
  const message = text.trim();
  const submit = (mode: Mode) => {
    if (!closed && message && !busy) send.mutate({ message: text, mode });
  };

  // repolish Task 11: Task → Plan → Work → Result.
  const sentenceRun = { ...r, pending_question_id: pending?.id ?? null };
  const status = statusOf(sentenceRun);
  const role = roleName(r.role);
  const live = r.status === "starting" || r.status === "running";
  const elapsed = minutesSince(r.created_at, live ? now : Date.parse(r.last_activity_at) || now);
  const elapsedText = elapsed < 1 ? "less than a minute" : `${elapsed} min`;

  return (
    <article className="run" data-run-id={r.id}>
      {run.isError && <ErrorNotice error={run.error} onRetry={() => void run.refetch()} />}
      <header className="run-head">
        <StatusRing
          status={status}
          quietMinutes={r.heartbeat?.minutes_since_output ?? undefined}
          size="md"
        />
        <h1>{statusSentence(sentenceRun, latest, now)}</h1>
        <p className="run-title">
          {task.data ? <Link to={`/tasks/${task.data.id}`}>{task.data.title}</Link> : <Skeleton className="skeleton-title" label="Loading the task" /> /* repolish final fix (B-M5) */}
        </p>
        <div className="run-actions">
          <button
            type="button"
            disabled={busy || r.status !== "running"}
            onClick={() => interrupt.mutate()}
          >
            Pause
          </button>
          {stopDialog}
          <button
            type="button"
            className="danger"
            disabled={busy || closed}
            onClick={() => {
              void confirmStop({
                title: "Stop this run?",
                consequence: "The agent's session ends and cannot be resumed.",
                confirmLabel: "Stop run",
              }).then((ok) => {
                if (ok) stop.mutate();
              });
            }}
          >
            Stop
          </button>
        </div>
        <details className="run-details">
          <summary>Details</summary>
          <p className="muted small" aria-label="Repo">
            repo <code>{task.data?.repo ?? "—"}</code>
          </p>
          <p className="muted small">
            run <code>{r.id}</code> · <span className="badge">{r.status}</span> {/* P2e Task 3: raw, in Details */}
          </p>
          <p className="muted small" aria-label="Worker">
            {r.runtime} · {r.account} · {r.role} · branch <code>{r.branch ?? "—"}</code>
          </p>
          {/* M4R Task 13: the heartbeat line (Core's clock, spec §12). */}
          {r.heartbeat && (
            <p className="muted small" aria-label="Heartbeat">
              {heartbeatLine(r.heartbeat, r.status)}
            </p>
          )}
          {/* end M4R Task 13 */}
          {/* Older payloads (and fixtures) carry no persona. */}
          {r.persona && <EffectiveSetup persona={r.persona} setup={r.setup ?? null} />}
        </details>
      </header>

      {/* 083 T6: where the task is (Plan → PR) and what the agent runs now */}
      {(task.data?.stage || activity.data) && (
        <div className="run-progress">
          {task.data?.stage && <Stepper steps={pipelineSteps(task.data.stage)} label="Stages" />}
          <LiveLine events={events} live={live} />
        </div>
      )}
      {notice && (
        <div className="card row">
          <p role="alert">{notice}</p>
          <button type="button" onClick={() => setNotice(null)}>
            Dismiss
          </button>
        </div>
      )}
      {pending && <DockedNote /> /* P2e Task 6: the card is in the dock below */}

      {r.plan?.length ? (
        <PlanChecklist items={r.plan} />
      ) : (
        <p className="muted run-elapsed">
          {live ? "Running" : "Ran"} for {elapsedText}
        </p>
      )}

      <section className="run-work" aria-labelledby="work-h">
        <h2 id="work-h">Work</h2>
        {cursor != null && (
          <button
            type="button"
            disabled={loadOlder.isPending}
            onClick={() => loadOlder.mutate({ before: cursor, anchor: headCursor ?? cursor })}
          >
            Load older
          </button>
        )}
        {loadOlder.error && <ErrorNotice error={loadOlder.error} prefix="Older activity: " />}
        {activity.isPending && <ListSkeleton rows={3} label="Loading activity" />}
        {activity.isError && <ErrorNotice error={activity.error} prefix="Activity: " onRetry={() => void activity.refetch()} />}
        {/* Older and newer pages merged, so a group never splits at a page edge. */}
        {activity.data && <WorkTimeline events={events} live={status === "working"} label="Activity" />}
      </section>

      <section className="run-result" aria-labelledby="result-h">
        <h2 id="result-h">Result</h2>
        {/* Plan docs PR: the live plan where "No changes yet" stood */}
        {planMode && livePlan.data ? (
          <>
            <p className="muted small">
              The plan in <code>.switchboard/plan.md</code>.{" "}
              {task.data && <Link to={`/tasks/${task.data.id}`}>Open the task to make it a docs PR ›</Link>}
            </p>
            <LivePlanText text={livePlan.data.text} />
          </>
        ) : (
          <>
            {files.isError && <p className="muted">Files unavailable: {reason(files.error)}</p>}
            {files.data && <FilesSummary files={files.data} />}
          </>
        )}
        {/* end Plan docs PR */}
      </section>

      {closed && (
        <p className="muted">This run is {r.status}; it no longer takes messages or commands.</p>
      )}
      {!closed && r.status !== "running" && (
        <p className="muted small">Pause works while the agent is running.</p>
      )}
      {/* P2e Task 6 */}
      {pending && (
        <DecisionDock
          total={dock.total}
          focusKey={pending.id}
          gone={closed ? `This run is ${r.status}, so this question can no longer be answered.` : undefined}
        >
          <QuestionCard
            key={pending.id}
            question={pending}
            focused={selectedQuestion === pending.id}
            showRunLink={false}
            onSelect={() => setSelectedQuestion(pending.id)}
            onAnswerError={onAnswerError}
          />
          {selectedQuestion !== pending.id && (
            <p className="muted small hint">
              Click the question to answer it with <kbd>a</kbd> / <kbd>d</kbd>.
            </p>
          )}
        </DecisionDock>
      )}
      {/* end P2e Task 6 */}
      <form
        className="composer run-composer"
        onSubmit={(event) => {
          event.preventDefault();
          submit("queue");
        }}
      >
        <textarea
          aria-label="Message to the agent"
          placeholder={`Message ${role}…`}
          value={text}
          rows={2}
          maxLength={32000}
          disabled={closed}
          onChange={(event) => {
            setText(event.target.value);
            setSent(null);
          }}
        />
        {/* Interrupting takes its own tap here; Send never interrupts. */}
        <details className="run-more" ref={more}>
          <summary>
            <span aria-hidden="true">⋯</span>
            <span className="sr-only">More send options</span>
          </summary>
          <div className="run-more-menu">
            <button
              type="button"
              disabled={closed || busy || !message}
              onClick={() => {
                if (more.current) more.current.open = false;
                submit("interrupt");
              }}
            >
              Send now (interrupts current step)
            </button>
          </div>
        </details>
        <button type="submit" className="primary" disabled={closed || busy || !message}>
          Send
        </button>
      </form>
      <p className="muted small run-hint">Send waits for the current step to finish.</p>
      {steerError && <p role="alert">{steerError}</p>}
      {sent && (
        <p className="muted small" role="status">
          {sent}
        </p>
      )}
    </article>
  );
  // end repolish Task 11
}

// M4R Task 13: "last output 9 min ago · last tool 2 min ago · last change
// 14 min ago · running: Bash 6 min, CPU advancing · 1 stall". The minutes
// are the server's (Core's clock); a part with nothing measured is left out.
// M4R final fix P: the open tool and the CPU are live facts. A run that is not
// starting or running (done, stopped, failed, waiting, idle) keeps its last
// snapshot, and its open tool counted against now reads "running: Bash 1500
// min"; so they show only while it is starting or running (the API sends
// none for the others, and an older server did).
const LIVE = ["starting", "running"];
// end M4R final fix P

function heartbeatLine(hb: RunHeartbeat, status: string /* M4R final fix P */): string {
  const ago = (what: string, minutes: number | null) =>
    minutes === null ? [] : [`last ${what} ${minutes} min ago`];
  const parts = [
    ...ago("output", hb.minutes_since_output),
    ...ago("tool", hb.minutes_since_tool),
    ...ago("change", hb.minutes_since_git_change),
  ];
  // M4R final fix P: nothing runs for a finished run; what it last did is all
  // there is to say.
  const live = LIVE.includes(status);
  if (live && hb.open_tool) {
    const cpu = hb.cpu === "unknown" ? "" : `, CPU ${hb.cpu}`;
    parts.push(`running: ${hb.open_tool.name} ${hb.open_tool.minutes} min${cpu}`);
  } else if (live) {
    parts.push("no tool running");
  }
  // end M4R final fix P
  if (hb.stalls > 0) parts.push(`${hb.stalls} stall${hb.stalls === 1 ? "" : "s"}`);
  return parts.join(" · ");
}
// end M4R Task 13

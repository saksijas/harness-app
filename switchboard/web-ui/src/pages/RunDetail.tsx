import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router";
import { ApiError, api, unwrap } from "../api/client";
import { keys, useActivity, useFiles, useInbox, useRun, useTask } from "../api/queries";
import type { ActivityPage, ApiEvent, Files, Question } from "../api/types";
import type { RunHeartbeat } from "../api/types"; // M4R Task 13
import { ActivityFeed } from "../components/ActivityFeed";
import { EffectiveSetup } from "../components/EffectiveSetup";
import { QuestionCard, answerErrorMessage, questionLabel } from "../components/QuestionCard";

type Mode = "queue" | "interrupt";

/** Older activity pages, valid only next to the newest page they were paged
 * from (`anchor` = that page's `next_before`). */
interface Older {
  anchor: number;
  events: ApiEvent[];
  cursor: number | null;
}

function reason(error: Error): string {
  return error instanceof ApiError ? error.message : "network error";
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
  const pending = inbox.data?.questions.find((q) => q.run_id === runId && q.status === "pending");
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

  if (run.isPending) return <p className="muted">Loading…</p>;
  if (run.isError) return <p role="alert">{run.error.message}</p>;
  const r = run.data;
  const closed = r.status === "done" || r.status === "stopped";
  const busy = send.isPending || interrupt.isPending || stop.isPending;
  const cursor = older ? older.cursor : headCursor;
  const message = text.trim();
  const submit = (mode: Mode) => {
    if (!closed && message && !busy) send.mutate({ message: text, mode });
  };

  return (
    <div className="panes two">
      <section aria-labelledby="run-heading">
        <h2 id="run-heading">
          {task.data ? <Link to={`/tasks/${task.data.id}`}>{task.data.title}</Link> : r.task_id}
        </h2>
        <p className="muted small">
          {r.id} · <span className={`badge status-${r.status}`}>{r.status}</span>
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

        {notice && (
          <div className="card row">
            <p role="alert">{notice}</p>
            <button type="button" onClick={() => setNotice(null)}>
              Dismiss
            </button>
          </div>
        )}
        {pending && (
          <>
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
          </>
        )}

        <h3>Activity</h3>
        {cursor != null && (
          <button
            type="button"
            disabled={loadOlder.isPending}
            onClick={() => loadOlder.mutate({ before: cursor, anchor: headCursor ?? cursor })}
          >
            Load older
          </button>
        )}
        {loadOlder.error && <p role="alert">Older activity: {reason(loadOlder.error)}</p>}
        {activity.isPending && <p className="muted">Loading activity…</p>}
        {activity.isError && <p role="alert">Activity: {reason(activity.error)}</p>}
        {activity.data && <ActivityFeed events={events} />}
      </section>

      <section aria-labelledby="steer-heading">
        <h2 id="steer-heading">Steer</h2>
        {closed && (
          <p className="muted">
            This run is {r.status}; it no longer takes messages or commands.
          </p>
        )}
        <form
          onSubmit={(event) => {
            event.preventDefault();
            submit("queue");
          }}
        >
          <textarea
            aria-label="Message to the agent"
            value={text}
            rows={4}
            maxLength={32000}
            disabled={closed}
            onChange={(event) => {
              setText(event.target.value);
              setSent(null);
            }}
          />
          <div className="actions">
            <button type="submit" className="primary" disabled={closed || busy || !message}>
              Send
            </button>
            <button
              type="button"
              disabled={closed || busy || !message}
              onClick={() => submit("interrupt")}
            >
              Interrupt and send
            </button>
          </div>
        </form>
        <div className="actions">
          <button
            type="button"
            disabled={busy || r.status !== "running"}
            onClick={() => interrupt.mutate()}
          >
            Interrupt
          </button>
          <button
            type="button"
            className="danger"
            disabled={busy || closed}
            onClick={() => {
              if (window.confirm("Stop this run for good? The agent's session ends.")) {
                stop.mutate();
              }
            }}
          >
            Stop
          </button>
        </div>
        {!closed && r.status !== "running" && (
          <p className="muted small">Interrupt works while the agent is running.</p>
        )}
        {steerError && <p role="alert">{steerError}</p>}
        {sent && (
          <p className="muted small" role="status">
            {sent}
          </p>
        )}

        {/* Older payloads (and fixtures) carry no persona. */}
        {r.persona && <EffectiveSetup persona={r.persona} setup={r.setup ?? null} />}

        <h2>Files changed</h2>
        {files.isError && <p className="muted">Files unavailable: {reason(files.error)}</p>}
        {files.data && <FileList files={files.data} />}
      </section>
    </div>
  );
}

function FileList({ files }: { files: Files }) {
  if (files.error) return <p className="muted">Files unavailable: {files.error}</p>;
  if (files.files.length === 0) return <p className="muted">No changes yet.</p>;
  const added = files.files.reduce((sum, f) => sum + (f.added ?? 0), 0);
  const deleted = files.files.reduce((sum, f) => sum + (f.deleted ?? 0), 0);
  const hidden = files.total - files.files.length;
  return (
    <>
      <p className="muted small">
        {files.total} file{files.total === 1 ? "" : "s"} · +{added} −{deleted}
        {hidden > 0 && ` in the ${files.files.length} shown`}
      </p>
      <ul className="files" aria-label="Files changed">
        {files.files.map((file) => (
          <li key={file.path}>
            <code>{file.path}</code>{" "}
            <span className="muted">
              {file.untracked
                ? "new"
                : file.added === null || file.deleted === null
                  ? "binary"
                  : `+${file.added} −${file.deleted}`}
            </span>
          </li>
        ))}
      </ul>
      {hidden > 0 && <p className="muted">and {hidden} more</p>}
    </>
  );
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

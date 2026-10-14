import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Link, useNavigate } from "react-router";
import { api, unwrap } from "../api/client";
import { keys, useInbox, useOverview } from "../api/queries"; // repolish Task 16
import type { Overview as OverviewData } from "../api/types";
import { useIsDesktop } from "../components/AppShell"; // repolish Task 16
import { QueueList, move as moveIds } from "../components/QueueList"; // repolish Task 16
import { useNewTask } from "../components/NewTaskSheet"; // repolish final fix (B-M2)
import { StatusPill } from "../components/StatusPill"; // repolish Task 5, P2e Task 3
import { fullStamp, relativeTime } from "../lib/chatTime"; // repolish Task 7
import { runActivity, sortAgents } from "../lib/plainActivity"; // agents-panel
import { pillOf, roleName, statusLabel, statusOf, type Status } from "../lib/status"; // repolish Task 5, 16; P2e Task 3
import type { ActiveRun } from "../api/types"; // repolish Task 5
import { step, useHotkeys, type HotkeyInfo } from "../lib/hotkeys"; // repolish Task 25
import { ErrorNotice } from "../components/Notice";
import { ListSkeleton } from "../components/Skeleton";

// repolish Task 5
const NEEDS: Status[] = ["needs_you", "stuck"];
// end repolish Task 5

// repolish Task 25
const AGENTS_KEYS: HotkeyInfo = {
  scope: "agents",
  labels: {
    "/": "Search agents",
    j: "Next agent",
    k: "Previous agent",
    Enter: "Open agent",
    "Alt+ArrowUp": "Move up in the queue",
    "Alt+ArrowDown": "Move down in the queue",
  },
};
// end repolish Task 25

export function Agents() {
  const overview = useOverview();
  const client = useQueryClient();
  const navigate = useNavigate();
  const newTask = useNewTask(); // repolish final fix (B-M2)
  const search = useRef<HTMLInputElement>(null);
  const [filter, setFilter] = useState("");
  // -1: nothing selected until j/k (like Questions), so Enter opens nothing.
  const [selected, setSelected] = useState(-1);

  const reorder = useMutation({
    mutationFn: (taskIds: string[]) =>
      unwrap(api.POST("/api/queue/reorder", { body: { task_ids: taskIds } })),
    onMutate: async (taskIds) => {
      // Optimistic: the list moves at once; a failure refetches the truth.
      // A refetch already in flight would land the old order over it.
      await client.cancelQueries({ queryKey: keys.overview });
      client.setQueryData<OverviewData>(keys.overview, (data) => {
        if (!data) return data;
        const byId = new Map(data.queue.map((t) => [t.id, t]));
        const queue = taskIds.flatMap((id) => (byId.has(id) ? [byId.get(id)!] : []));
        return { ...data, queue };
      });
    },
    onSettled: () => void client.invalidateQueries({ queryKey: keys.overview }),
  });

  // repolish Task 16
  const desktop = useIsDesktop();
  const inbox = useInbox();
  const [queueSel, setQueueSel] = useState<string | null>(null);
  // end repolish Task 16

  const queueDraft = useMutation({
    mutationFn: (taskId: string) =>
      unwrap(api.POST("/api/tasks/{task_id}/queue", { params: { path: { task_id: taskId } } })),
    onSettled: () => void client.invalidateQueries({ queryKey: keys.overview }),
  });

  const needle = filter.trim().toLowerCase();
  const runs = sortAgents(overview.data?.runs ?? []).filter( // agents-panel: waiting first
    (run) => !needle || `${run.title} ${run.id} ${run.status}`.toLowerCase().includes(needle),
  );
  // repolish Task 5: each run once; Needs you first, then Working.
  const needs = runs.filter((r) => NEEDS.includes(statusOf(r)));
  const working = runs.filter((r) => !NEEDS.includes(statusOf(r)));
  const ordered = [...needs, ...working];
  // end repolish Task 5
  const index = selected < 0 ? -1 : Math.min(selected, ordered.length - 1);
  const move = (delta: number) =>
    setSelected(index === -1 ? 0 : step(index, delta, ordered.length));

  // repolish Task 16: Alt+Up/Down moves the selected queue row (laptop).
  const nudge = (delta: number) => {
    if (!desktop || reorder.isPending || !queueSel) return;
    const ids = (overview.data?.queue ?? []).map((t) => t.id);
    const from = ids.indexOf(queueSel);
    const next = moveIds(ids, from, from + delta);
    if (next !== ids) reorder.mutate(next);
  };
  // end repolish Task 16

  useHotkeys({
    "Alt+ArrowUp": () => nudge(-1), // repolish Task 16
    "Alt+ArrowDown": () => nudge(1), // repolish Task 16
    "/": () => search.current?.focus(),
    j: () => move(1),
    k: () => move(-1),
    Enter: () => {
      const run = index === -1 ? undefined : ordered[index];
      if (run) void navigate(`/runs/${run.id}`);
    },
  }, true, AGENTS_KEYS); // repolish Task 25

  if (overview.isPending) return <ListSkeleton rows={4} />;
  if (overview.isError) return <ErrorNotice error={overview.error} onRetry={() => void overview.refetch()} />;
  const data = overview.data;

  // repolish Task 16: runs that ended since local midnight, newest first.
  const midnight = new Date();
  midnight.setHours(0, 0, 0, 0);
  const doneToday = (inbox.data?.runs ?? [])
    .filter((r) => (r.status === "done" || r.status === "stopped") && new Date(r.last_activity_at) >= midnight)
    .sort((a, b) => b.last_activity_at.localeCompare(a.last_activity_at));
  // end repolish Task 16

  // repolish Task 5
  const noMatch = needle !== "" && ordered.length === 0 && data.runs.length > 0;
  const empty = !noMatch && ordered.length === 0 && data.queue.length === 0 && data.drafts.length === 0;
  const row = (run: ActiveRun) => {
    const name = run.title || roleName(run.role); // repolish final fix (B-M5): never the id
    const status = statusOf(run); // repolish Task 16
    return (
      <li key={run.id} className={ordered[index] === run ? "selected" : undefined}>
        <div className="row agent-row">
          <StatusPill status={pillOf(status, run.minutes_since_output ?? undefined)} showWord={false} />
          <Link to={`/runs/${run.id}`} title={name}>
            {run.short_title || name}
          </Link>
          <span className="muted small">{roleName(run.role)}</span>
        </div>
        <div className="agent-activity" aria-label={`Latest activity of ${name}`}>
          {runActivity(run)}
        </div>
        <div className="muted small agent-meta">
          {status === "quiet" && `${statusLabel(status, run.minutes_since_output ?? undefined)} · `}
          <span title={fullStamp(run.last_activity_at)}>{relativeTime(run.last_activity_at)}</span>
        </div>
      </li>
    );
  };

  return (
    <div className="agents-page">
      <div className="agents-head">
        <h1>Agents</h1>
        {/* repolish final fix (B-M2): the sheet opens in place, over Agents */}
        <button type="button" className="button agents-add" aria-label="New task" onClick={() => newTask.open()}>
          +
        </button>
        {/* end repolish final fix */}
      </div>
      <input
        ref={search}
        type="search"
        className="search"
        placeholder="Filter runs  ( / )"
        aria-label="Filter runs"
        value={filter}
        onChange={(event) => setFilter(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Escape") event.currentTarget.blur();
        }}
      />
      {noMatch && <p className="muted">No agents match.</p>}
      {empty && <p className="muted">Nothing running. Start a task with +.</p>}
      {needs.length > 0 && (
        <section aria-labelledby="needs-heading">
          <h2 id="needs-heading">Needs you</h2>
          <ul className="runs agents">{needs.map(row)}</ul>
        </section>
      )}
      {working.length > 0 && (
        <section aria-labelledby="working-heading">
          <h2 id="working-heading">Working</h2>
          <ul className="runs agents">{working.map(row)}</ul>
        </section>
      )}
      {data.queue.length > 0 && (
        <section aria-labelledby="queue-heading">
          <h2 id="queue-heading">Up next</h2>
          <QueueList
            tasks={data.queue}
            busy={reorder.isPending}
            onReorder={(ids) => reorder.mutate(ids)}
            selectedId={queueSel}
            onSelect={setQueueSel}
          />
          {reorder.error && <ErrorNotice error={reorder.error} />}
        </section>
      )}
      {/* repolish Task 16 */}
      {doneToday.length > 0 && (
        <section aria-labelledby="done-heading">
          <h2 id="done-heading" className="sr-only">
            Done today
          </h2>
          <details className="done-today">
            <summary>Done today ({doneToday.length})</summary>
            <ul className="runs agents">
              {doneToday.map((r) => (
                <li key={r.id}>
                  <div className="row agent-row">
                    <StatusPill status={pillOf("done")} showWord={false} />
                    <Link to={`/runs/${r.id}`} title={r.id}>
                      {roleName(r.role)}
                    </Link>
                    <span className="muted small" title={fullStamp(r.last_activity_at)}>{relativeTime(r.last_activity_at)}</span>
                  </div>
                </li>
              ))}
            </ul>
          </details>
        </section>
      )}
      {/* end repolish Task 16 */}
      {data.drafts.length > 0 && (
        <section aria-labelledby="drafts-heading">
          <h2 id="drafts-heading">Drafts</h2>
          <ul className="drafts">
            {data.drafts.map((task) => (
              <li key={task.id} className="row">
                <Link to={`/tasks/${task.id}`} title={task.title}>
                  {task.short_title || task.title}
                </Link>
                <button
                  type="button"
                  disabled={queueDraft.isPending}
                  onClick={() => queueDraft.mutate(task.id)}
                >
                  Queue
                </button>
              </li>
            ))}
          </ul>
          {queueDraft.error && <ErrorNotice error={queueDraft.error} />}
        </section>
      )}
    </div>
  );
  // end repolish Task 5
}

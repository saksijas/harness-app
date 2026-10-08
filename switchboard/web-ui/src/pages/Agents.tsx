import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Link, useNavigate } from "react-router";
import { api, unwrap } from "../api/client";
import { keys, useOverview } from "../api/queries";
import type { Overview as OverviewData } from "../api/types";
import { QueueList } from "../components/QueueList";
import { StatusRing } from "../components/StatusRing"; // repolish Task 5
import { ago } from "../lib/format"; // repolish Task 5
import { runActivity, sortAgents } from "../lib/plainActivity"; // agents-panel
import { roleName, statusOf, type Status } from "../lib/status"; // repolish Task 5
import type { ActiveRun } from "../api/types"; // repolish Task 5
import { step, useHotkeys } from "../lib/hotkeys";

// repolish Task 5
const NEEDS: Status[] = ["needs_you", "stuck"];
// end repolish Task 5

export function Agents() {
  const overview = useOverview();
  const client = useQueryClient();
  const navigate = useNavigate();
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

  useHotkeys({
    "/": () => search.current?.focus(),
    j: () => move(1),
    k: () => move(-1),
    Enter: () => {
      const run = index === -1 ? undefined : ordered[index];
      if (run) void navigate(`/runs/${run.id}`);
    },
  });

  if (overview.isPending) return <p className="muted">Loading…</p>;
  if (overview.isError) return <p role="alert">{overview.error.message}</p>;
  const data = overview.data;

  // repolish Task 5
  const noMatch = needle !== "" && ordered.length === 0 && data.runs.length > 0;
  const empty = !noMatch && ordered.length === 0 && data.queue.length === 0 && data.drafts.length === 0;
  const row = (run: ActiveRun) => {
    const name = run.title || run.id;
    return (
      <li key={run.id} className={ordered[index] === run ? "selected" : undefined}>
        <div className="row agent-row">
          <StatusRing status={statusOf(run)} showLabel={false} />
          <Link to={`/runs/${run.id}`} title={name}>
            {run.short_title || name}
          </Link>
          <span className="muted small">{roleName(run.role)}</span>
        </div>
        <div className="agent-activity" aria-label={`Latest activity of ${name}`}>
          {runActivity(run)}
        </div>
        <div className="muted small agent-meta">{ago(run.last_activity_at)}</div>
      </li>
    );
  };

  return (
    <div className="agents-page">
      <div className="agents-head">
        <h1>Agents</h1>
        <Link to="/tasks/new" className="button agents-add" aria-label="New task">
          +
        </Link>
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
          />
          {reorder.error && <p role="alert">{reorder.error.message}</p>}
        </section>
      )}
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
          {queueDraft.error && <p role="alert">{queueDraft.error.message}</p>}
        </section>
      )}
    </div>
  );
  // end repolish Task 5
}

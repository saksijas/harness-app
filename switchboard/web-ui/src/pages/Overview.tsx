import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
import { Link, useNavigate } from "react-router";
import { api, unwrap } from "../api/client";
import { keys, useOverview } from "../api/queries";
import type { Overview as OverviewData } from "../api/types";
import { Inbox } from "../components/Inbox";
import { QueueList } from "../components/QueueList";
import { ago, describeEvent } from "../lib/format";
import { step, useHotkeys } from "../lib/hotkeys";

export function Overview() {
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
  const runs = (overview.data?.runs ?? []).filter(
    (run) => !needle || `${run.title} ${run.id} ${run.status}`.toLowerCase().includes(needle),
  );
  const index = selected < 0 ? -1 : Math.min(selected, runs.length - 1);
  const move = (delta: number) =>
    setSelected(index === -1 ? 0 : step(index, delta, runs.length));

  useHotkeys({
    "/": () => search.current?.focus(),
    j: () => move(1),
    k: () => move(-1),
    Enter: () => {
      const run = index === -1 ? undefined : runs[index];
      if (run) void navigate(`/runs/${run.id}`);
    },
  });

  if (overview.isPending) return <p className="muted">Loading…</p>;
  if (overview.isError) return <p role="alert">{overview.error.message}</p>;
  const data = overview.data;

  return (
    <div className="panes">
      <Inbox overview={data} />

      <section aria-labelledby="runs-heading">
        <h2 id="runs-heading">Agents</h2>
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
        {runs.length === 0 && <p className="muted">No agents running.</p>}
        <ul className="runs">
          {runs.map((run, i) => (
            <li key={run.id} className={i === index ? "selected" : undefined}>
              <div className="row">
                <Link to={`/runs/${run.id}`}>{run.title || run.id}</Link>
                <span className={`badge status-${run.status}`}>{run.status}</span>
              </div>
              <div className="latest" aria-label={`Latest activity of ${run.title || run.id}`}>
                {run.latest ? describeEvent(run.latest) : "—"}
              </div>
              <div className="muted small">
                {run.runtime} · {run.account} · {ago(run.last_activity_at)}
                {run.pending_question_id && (
                  <>
                    {" · "}
                    <Link to={`/questions/${run.pending_question_id}`}>question waiting</Link>
                  </>
                )}
              </div>
            </li>
          ))}
        </ul>
      </section>

      <section aria-labelledby="queue-heading">
        <h2 id="queue-heading">Queue</h2>
        <QueueList
          tasks={data.queue}
          busy={reorder.isPending}
          onReorder={(ids) => reorder.mutate(ids)}
        />
        {reorder.error && <p role="alert">{reorder.error.message}</p>}
        <h3>Drafts</h3>
        {data.drafts.length === 0 && <p className="muted">No drafts.</p>}
        <ul className="drafts">
          {data.drafts.map((task) => (
            <li key={task.id} className="row">
              <Link to={`/tasks/${task.id}`}>{task.title}</Link>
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
        <Link className="button" to="/tasks/new">
          New task
        </Link>
      </section>
    </div>
  );
}

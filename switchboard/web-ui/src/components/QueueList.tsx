import { useState } from "react";
import { Link } from "react-router";
import type { Task } from "../api/types";

/** The new order after moving the task at `from` to `to`. */
export function move(ids: string[], from: number, to: number): string[] {
  if (from === to || from < 0 || to < 0 || from >= ids.length || to >= ids.length) return ids;
  const next = [...ids];
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item as string);
  return next;
}

interface Props {
  tasks: Task[];
  onReorder: (taskIds: string[]) => void;
  busy?: boolean;
}

/** Queued tasks: drag to reorder (laptop) or the up/down buttons (phone). */
export function QueueList({ tasks, onReorder, busy = false }: Props) {
  const [dragging, setDragging] = useState<number | null>(null);
  const ids = tasks.map((t) => t.id);
  const reorder = (from: number, to: number) => {
    if (busy) return;
    const next = move(ids, from, to);
    if (next !== ids) onReorder(next);
  };

  if (!tasks.length) return <p className="muted">Queue is empty.</p>;
  return (
    <ol className="queue" aria-label="Queue">
      {tasks.map((task, index) => (
        <li
          key={task.id}
          draggable={!busy}
          className={dragging === index ? "dragging" : undefined}
          onDragStart={(event) => {
            setDragging(index);
            event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData("text/plain", task.id);
          }}
          onDragOver={(event) => event.preventDefault()}
          onDrop={(event) => {
            event.preventDefault();
            if (dragging !== null) reorder(dragging, index);
            setDragging(null);
          }}
          onDragEnd={() => setDragging(null)}
        >
          <span className="handle" aria-hidden="true">
            ⋮⋮
          </span>
          <Link to={`/tasks/${task.id}`} title={task.title}>{task.short_title || task.title}</Link> {/* repolish Task 5 */}
          <span className="spacer" />
          <button
            type="button"
            aria-label={`Move ${task.title} up`}
            disabled={busy || index === 0}
            onClick={() => reorder(index, index - 1)}
          >
            ↑
          </button>
          <button
            type="button"
            aria-label={`Move ${task.title} down`}
            disabled={busy || index === tasks.length - 1}
            onClick={() => reorder(index, index + 1)}
          >
            ↓
          </button>
        </li>
      ))}
    </ol>
  );
}

import { useRef, useState } from "react"; // repolish Task 16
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

// repolish Task 16
/** `id` sent to one end of the order; the same array when nothing changes. */
export function moveTo(order: string[], id: string, where: "top" | "bottom"): string[] {
  const from = order.indexOf(id);
  return move(order, from, where === "top" ? 0 : order.length - 1);
}

const LONG_PRESS_MS = 300;
const FALLBACK_ROW = 56; // jsdom cannot measure
// end repolish Task 16

interface Props {
  tasks: Task[];
  onReorder: (taskIds: string[]) => void;
  busy?: boolean;
  // repolish Task 16
  onStart?: (taskId: string) => void;
  /** The refusal of "Start now", shown inside that task's row. */
  startError?: { id: string; message: string } | null;
  selectedId?: string | null;
  onSelect?: (taskId: string) => void;
  // end repolish Task 16
}

/** Queued tasks: drag to reorder (laptop), long-press the handle or use the
 * row menu (phone); the up/down buttons show on a laptop. */
export function QueueList({
  tasks,
  onReorder,
  busy = false,
  onStart, // repolish Task 16
  startError = null, // repolish Task 16
  selectedId = null, // repolish Task 16
  onSelect, // repolish Task 16
}: Props) {
  const [dragging, setDragging] = useState<number | null>(null);
  // repolish Task 16: long-press drag from the handle (touch and mouse).
  const [held, setHeld] = useState<{ index: number; dy: number; row: number } | null>(null);
  const press = useRef<{ timer: number; y: number; index: number; row: number; on: boolean } | null>(null);
  const swallowClick = useRef(false);
  const endPress = () => {
    if (press.current) window.clearTimeout(press.current.timer);
    press.current = null;
  };
  // end repolish Task 16
  const ids = tasks.map((t) => t.id);
  const reorder = (from: number, to: number) => {
    if (busy) return;
    const next = move(ids, from, to);
    if (next !== ids) onReorder(next);
  };

  // repolish Task 16
  const targetOf = (h: { index: number; dy: number; row: number }) =>
    Math.min(Math.max(h.index + Math.round(h.dy / h.row), 0), tasks.length - 1);
  const shift = (index: number): string | undefined => {
    if (!held) return undefined;
    if (index === held.index) return `translateY(${held.dy}px)`;
    const to = targetOf(held);
    if (held.index < index && index <= to) return `translateY(${-held.row}px)`;
    if (to <= index && index < held.index) return `translateY(${held.row}px)`;
    return undefined;
  };
  const closeMenu = (target: HTMLElement) => target.closest("details")?.removeAttribute("open");
  // end repolish Task 16

  if (!tasks.length) return <p className="muted">Queue is empty.</p>;
  return (
    <ol className="queue" aria-label="Queue">
      {tasks.map((task, index) => (
        <li
          key={task.id}
          draggable={!busy}
          className={
            [dragging === index || held?.index === index ? "dragging" : "", selectedId === task.id ? "selected" : ""]
              .filter(Boolean)
              .join(" ") || undefined
          } // repolish Task 16
          style={{ transform: shift(index) }} // repolish Task 16
          onClick={() => onSelect?.(task.id)} // repolish Task 16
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
          {/* repolish Task 16: a 44px handle; hold 300 ms, then drag */}
          <button
            type="button"
            className="drag-handle"
            aria-label={`Reorder ${task.short_title || task.title}`}
            disabled={busy}
            onContextMenu={(event) => event.preventDefault()}
            onPointerDown={(event) => {
              const row = event.currentTarget.closest("li")?.getBoundingClientRect().height || FALLBACK_ROW;
              endPress();
              press.current = {
                y: event.clientY,
                index,
                row,
                on: false,
                timer: window.setTimeout(() => {
                  if (!press.current) return;
                  press.current.on = true;
                  setHeld({ index, dy: 0, row });
                }, LONG_PRESS_MS),
              };
              try {
                event.currentTarget.setPointerCapture?.(event.pointerId);
              } catch {
                /* capture is a nicety */
              }
            }}
            onPointerMove={(event) => {
              const p = press.current;
              if (!p) return;
              if (!p.on) {
                // Moving before the hold completes is a scroll, not a drag.
                if (Math.abs(event.clientY - p.y) > 8) endPress();
                return;
              }
              setHeld({ index: p.index, dy: event.clientY - p.y, row: p.row });
            }}
            onPointerUp={(event) => {
              const p = press.current;
              endPress();
              if (!p?.on) return;
              swallowClick.current = true;
              const h = { index: p.index, dy: event.clientY - p.y, row: p.row };
              setHeld(null);
              reorder(h.index, targetOf(h));
            }}
            onPointerCancel={() => {
              endPress();
              setHeld(null);
            }}
            onClick={(event) => {
              event.stopPropagation();
              if (swallowClick.current) {
                swallowClick.current = false;
                event.preventDefault();
              }
            }}
          >
            ⋮⋮
          </button>
          {/* end repolish Task 16 */}
          <Link to={`/tasks/${task.id}`} title={task.title}>{task.short_title || task.title}</Link> {/* repolish Task 5 */}
          <span className="spacer" />
          {/* repolish Task 16: the row menu */}
          <details className="row-menu" onClick={(event) => event.stopPropagation()}>
            <summary aria-label={`Actions for ${task.short_title || task.title}`}>⋯</summary>
            <div className="row-menu-list">
              <button
                type="button"
                disabled={busy || index === 0}
                onClick={(event) => {
                  closeMenu(event.currentTarget);
                  const next = moveTo(ids, task.id, "top");
                  if (next !== ids) onReorder(next);
                }}
              >
                Move to top
              </button>
              <button
                type="button"
                disabled={busy || index === tasks.length - 1}
                onClick={(event) => {
                  closeMenu(event.currentTarget);
                  const next = moveTo(ids, task.id, "bottom");
                  if (next !== ids) onReorder(next);
                }}
              >
                Move to bottom
              </button>
              {onStart && (
                <button
                  type="button"
                  disabled={busy}
                  onClick={(event) => {
                    closeMenu(event.currentTarget);
                    onStart(task.id);
                  }}
                >
                  Start now
                </button>
              )}
            </div>
          </details>
          {startError?.id === task.id && (
            <p role="alert" className="row-error">
              {startError.message}
            </p>
          )}
          {/* end repolish Task 16 */}
          <button
            type="button"
            className="move-btn" /* repolish Task 16: laptop only (CSS) */
            aria-label={`Move ${task.title} up`}
            disabled={busy || index === 0}
            onClick={() => reorder(index, index - 1)}
          >
            ↑
          </button>
          <button
            type="button"
            className="move-btn" /* repolish Task 16: laptop only (CSS) */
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

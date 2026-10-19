// Pair Task 21: one Feed thread (one task) as a disclosure. Closed, it shows
// the task's dot, title, unread mark and newest entry; opened, its newest
// entries (at most five, "and n more") with the agent's last words before
// each. Opening an unread thread is the attention gate's acknowledgement
// (POST /api/tasks/{id}/ack): its unread mark ends here, on Home and in the
// badge.
// Entry text and previews are text nodes, never Markdown or HTML.
import { useId, useState } from "react";
import { Link } from "react-router";
import { useAckThread } from "../api/queries";
import type { FeedThread as Thread } from "../api/types";
import { ageText, dotWord } from "../lib/cards";
import { StateDot, UnreadDot } from "./TaskCard";

const ago = (at: string, now: number) => ageText(Math.max(0, Math.floor((now - Date.parse(at)) / 1000)));

export function FeedThread({ thread, onOpen }: { thread: Thread; onOpen?: (taskId: string) => void }) {
  const [open, setOpen] = useState(false);
  const ack = useAckThread();
  const bodyId = useId();
  const now = Date.now();
  const newest = thread.entries[0];
  const toggle = () => {
    const next = !open;
    setOpen(next);
    if (next) {
      if (thread.unread) ack.mutate(thread.task_id); // only news is acknowledged
      onOpen?.(thread.task_id);
    }
  };
  return (
    <li className="feed-thread" data-task={thread.task_id} data-unread={thread.unread || undefined}>
      <button type="button" className="feed-thread-head" aria-expanded={open} aria-controls={bodyId} onClick={toggle}>
        <StateDot dot={thread.dot} label={dotWord(thread.dot)} />
        <span className="feed-thread-main">
          <span className="feed-thread-title">{thread.title}</span>
          {newest && <span className="feed-thread-latest muted small">{newest.text}</span>}
        </span>
        {thread.unread && <UnreadDot />}
        <span className="feed-thread-age muted small">{ago(thread.last_at, now)}</span>
      </button>
      {open && (
        <div id={bodyId} className="feed-thread-body">
          <p className="muted small">{[thread.repo, thread.branch].filter(Boolean).join(" · ")}</p>
          {thread.entries.length === 0 && <p className="muted small">Nothing new yet.</p>}
          <ol className="feed-entries">
            {thread.entries.map((e) => (
              <li key={e.id} className="feed-entry" data-kind={e.kind}>
                <span className="feed-entry-text">{e.text}</span>
                <span className="muted small"> · {ago(e.at, now)}</span>
                {e.preview && <p className="feed-entry-preview">{e.preview}</p>}
              </li>
            ))}
          </ol>
          {thread.more > 0 && <p className="muted small">and {thread.more} more</p>}
          <Link className="button" to={`/tasks/${thread.task_id}`}>
            Open task
          </Link>
        </div>
      )}
    </li>
  );
}

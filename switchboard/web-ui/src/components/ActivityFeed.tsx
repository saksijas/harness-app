import { memo } from "react";
import type { ApiEvent } from "../api/types";
import { describeEvent } from "../lib/format";

const HIDDEN = new Set(["run.session"]);

/** A run's activity: assistant text and tool calls as they happen. Agent text
 * is untrusted: React text only. Memoised: it re-renders only when `events`
 * changes, not on every keystroke in the page around it. */
export const ActivityFeed = memo(function ActivityFeed({ events }: { events: ApiEvent[] }) {
  const shown = events.filter((e) => !HIDDEN.has(e.kind));
  if (!shown.length) return <p className="muted">No activity yet.</p>;
  return (
    <ol className="feed" aria-label="Activity">
      {shown.map((event) => (
        <li key={event.id} className={`feed-${event.kind.replace(".", "-")}`}>
          <time dateTime={event.at}>{event.at.slice(11, 19)}</time>
          {event.kind === "run.message" ? (
            <p className="message">{describeEvent(event)}</p>
          ) : (
            <code>{describeEvent(event)}</code>
          )}
        </li>
      ))}
    </ol>
  );
});

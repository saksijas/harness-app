// 051 Task 4 (spec 2026-11-03-051 §8): the thread's header. The title (click
// to rename), "current" (the session Telegram talks to) or Make current, the
// message count, and Archive (never the current one: start a new session
// first) or Unarchive.
import { useState } from "react";
import { type ChatSession, useMakeCurrent, usePatchSession } from "../../api/chatSessions";
import { plainError } from "../../lib/plainError";
import { displayTitle } from "../sessions/sessionText";

export function SessionHeader({ session }: { session: ChatSession }) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const patch = usePatchSession();
  const makeCurrent = useMakeCurrent();
  const error = patch.error ?? makeCurrent.error;
  const save = () => {
    const title = draft.trim();
    if (!title || title === session.title) return setEditing(false);
    patch.mutate({ id: session.id, title }, { onSuccess: () => setEditing(false) });
  };
  const count = `${session.messages} message${session.messages === 1 ? "" : "s"}`;
  return (
    <header className="session-head">
      {editing ? (
        <form
          className="session-rename"
          onSubmit={(e) => {
            e.preventDefault();
            save();
          }}
        >
          <input
            aria-label="Session title"
            value={draft}
            maxLength={120}
            autoFocus
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => e.key === "Escape" && setEditing(false)}
          />
          <button type="submit" disabled={patch.isPending}>
            Save
          </button>
          <button type="button" className="ghost" onClick={() => setEditing(false)}>
            Cancel
          </button>
        </form>
      ) : (
        <h2 className="session-title">
          <button
            type="button"
            className="session-title-button"
            title="Rename this session"
            onClick={() => {
              setDraft(session.title);
              setEditing(true);
            }}
          >
            {displayTitle(session.title)}
          </button>
        </h2>
      )}
      <span className="session-meta muted small">
        {session.current ? (
          <span className="session-current" title="Telegram talks to this session">
            <span className="session-dot" aria-hidden="true" /> current
          </span>
        ) : (
          <button
            type="button"
            className="ghost"
            disabled={makeCurrent.isPending}
            onClick={() => makeCurrent.mutate(session.id)}
          >
            {makeCurrent.isPending ? "finishing the current reply…" : "Make current"}
          </button>
        )}
        <span>{count}</span>
        {session.archived_at ? (
          <button
            type="button"
            className="ghost"
            disabled={patch.isPending}
            onClick={() => patch.mutate({ id: session.id, archived: false })}
          >
            Unarchive
          </button>
        ) : (
          !session.current && (
            <button
              type="button"
              className="ghost"
              disabled={patch.isPending}
              onClick={() => patch.mutate({ id: session.id, archived: true })}
            >
              Archive
            </button>
          )
        )}
      </span>
      {error && (
        <p className="session-error small" role="alert">
          {plainError(error)}
        </p>
      )}
    </header>
  );
}

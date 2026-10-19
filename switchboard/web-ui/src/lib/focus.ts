// Pair Task 17: what the operator is looking at (Pair Task 3's POST
// /api/focus). While a task's page is open and the tab is visible, Telegram
// holds that task's pushes; it sends them when the focus moves, the tab is
// hidden or the stream ends (the server drops a closed stream's focus).
import { useEffect } from "react";
import { useLocation } from "react-router";
import { api } from "../api/client";
import { useStreamId } from "../live/LiveEvents";

/** The task a path shows: /tasks/:id and its sub-pages, never /tasks/new. */
export function focusedTask(pathname: string): string | null {
  const id = /^\/tasks\/([^/]+)/.exec(pathname)?.[1];
  return id && id !== "new" ? decodeURIComponent(id) : null;
}

/** POST /api/focus; a failure (the stream ended meanwhile) is dropped: the
 * next stream reports again. */
export function reportFocus(streamId: string, taskId: string | null): void {
  void api
    .POST("/api/focus", { body: { stream_id: streamId, task_id: taskId }, keepalive: true })
    .catch(() => undefined);
}

/** Report the focused task on every route change and stream (re)connect;
 * a hidden tab reports none, a visible one reports the page's task again.
 * Mounted once, in the app shell. */
export function useFocusReporting(): void {
  const { pathname } = useLocation();
  const streamId = useStreamId();
  const task = focusedTask(pathname);
  useEffect(() => {
    if (streamId === null) return;
    const send = () => reportFocus(streamId, document.visibilityState === "hidden" ? null : task);
    send();
    document.addEventListener("visibilitychange", send);
    return () => document.removeEventListener("visibilitychange", send);
  }, [streamId, task]);
}

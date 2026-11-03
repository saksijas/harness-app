// workspace Task 6 (spec §3): a run's transcript, live. The latest page
// first, then the run's own SSE stream from its newest seq (EventSource
// resends Last-Event-ID when it reconnects). A replayed frame is dropped; a
// frame past a gap, or a `reset`, refetches the latest page and merges it
// (lib/transcript). An `event: state` frame refreshes the workspace tree, so
// the session header (drawn from the tree) follows the run's state.
import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";
import { api, unwrap } from "../../api/client";
import { agentKeys } from "../../api/agents"; // 048 Task 6
import { keys } from "../../api/queries";
import type { TranscriptEntry, TranscriptPage } from "../../api/types";
import { addFrame, addOlder, fromPage, mergeLatest, type Log } from "../../lib/transcript";

export const TRANSCRIPT_PAGE = 100;
const OLDER_PAGE = 200;
const RETRY_MS = 5000;

/** 048 Task 6: whose transcript: a run's (the Workspace) or any agent's
 * (`/api/agents/{id}`: a run id or an agent session id). */
export type TranscriptVia = "run" | "agent";

const fetchPage = (
  runId: string,
  before?: number,
  limit = TRANSCRIPT_PAGE,
  via: TranscriptVia = "run",
): Promise<TranscriptPage> => {
  const query = before === undefined ? { limit } : { before, limit };
  if (via === "agent")
    return unwrap(api.GET("/api/agents/{agent_id}/transcript", { params: { path: { agent_id: runId }, query } }));
  return unwrap(api.GET("/api/runs/{run_id}/transcript", { params: { path: { run_id: runId }, query } }));
};

const streamUrl = (id: string, via: TranscriptVia, after: number) =>
  `/api/${via === "agent" ? "agents" : "runs"}/${encodeURIComponent(id)}/transcript/stream?after=${after}`;

export interface Transcript {
  log: Log | null;
  error: unknown;
  loadingOlder: boolean;
  loadOlder: () => void;
  retry: () => void;
}

export function useTranscript(runId: string, via: TranscriptVia = "run"): Transcript {
  const client = useQueryClient();
  const [log, setLog] = useState<Log | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const current = useRef<Log | null>(null);
  current.current = log;

  useEffect(() => {
    let closed = false;
    let source: EventSource | undefined;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let refetching = false;
    setLog(null);
    setError(null);

    const latest = () => {
      if (refetching) return;
      refetching = true;
      fetchPage(runId, undefined, TRANSCRIPT_PAGE, via)
        .then((page) => !closed && setLog((prev) => (prev ? mergeLatest(prev, page) : fromPage(page))))
        .catch(() => {}) // the stream stays; the next gap or reset tries again
        .finally(() => (refetching = false));
    };

    const connect = () => {
      const after = current.current?.last ?? 0;
      source = new EventSource(streamUrl(runId, via, after));
      source.onmessage = (message: MessageEvent<string>) => {
        let entry: TranscriptEntry;
        try {
          entry = JSON.parse(message.data) as TranscriptEntry;
        } catch {
          return;
        }
        setLog((prev) => {
          const next = addFrame(prev ?? fromPage({ entries: [], next_before: null, legacy: false }), entry);
          if (next.stale && !prev?.stale) setTimeout(latest, 0);
          return next;
        });
      };
      source.addEventListener("reset", latest);
      source.addEventListener("state", () => {
        void client.invalidateQueries({ queryKey: keys.workspaceTree });
        void client.invalidateQueries({ queryKey: agentKeys.all }); // 048 Task 6
      });
      source.onerror = () => {
        // closed for good (a 503 at the slot cap): try again; else the browser reconnects
        if (source?.readyState === EventSource.CLOSED && !closed) retry = setTimeout(connect, RETRY_MS);
      };
    };

    fetchPage(runId, undefined, TRANSCRIPT_PAGE, via)
      .then((page) => {
        if (closed) return;
        const first = fromPage(page);
        current.current = first;
        setLog(first);
        if (!first.legacy) connect(); // a legacy run has no transcript rows to stream
      })
      .catch((e: unknown) => !closed && setError(e));

    return () => {
      closed = true;
      source?.close();
      clearTimeout(retry);
    };
  }, [runId, via, client, attempt]);

  const loadOlder = useCallback(() => {
    const before = current.current?.olderBefore;
    if (before === null || before === undefined || loadingOlder) return;
    setLoadingOlder(true);
    fetchPage(runId, before, OLDER_PAGE, via)
      .then((page) => setLog((prev) => (prev ? addOlder(prev, page) : fromPage(page))))
      .catch((e: unknown) => setError(e))
      .finally(() => setLoadingOlder(false));
  }, [runId, via, loadingOlder]);

  return { log, error, loadingOlder, loadOlder, retry: () => setAttempt((n) => n + 1) };
}

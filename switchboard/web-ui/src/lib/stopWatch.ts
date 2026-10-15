import { postKeepalive } from "../api/client";
import { withUndo, type UndoHandle } from "./undo";

// P2e Task 10 fix round 2 (R11): "Stop watching" is deferred like Done. The stop is
// not sent until the 5 s Undo window ends; Undo cancels it on the client, so no
// re-watch call is needed (a stopped watch cannot be re-watched). Leaving the page
// or hiding the tab sends it at once (keepalive), as Done does.

/** The stop endpoint; `postKeepalive` has no generated client, so a test pins this against the schema. */
export const stopWatchPath = (watchId: string) => `/api/pr-watches/${watchId}/stop`;

export function stopWatchWithUndo(opts: {
  name: string;
  id: string;
  /** The normal send (the mutation, which refreshes the lists). */
  send: () => Promise<unknown>;
  /** The page is going away: the stop went out by keepalive; refresh what is on screen. */
  afterKeepalive: () => void;
  /** Undo, or the stop settled (so the button works again). */
  reset: () => void;
}): UndoHandle {
  const { name, id, send, afterKeepalive, reset } = opts;
  return withUndo(
    `Stopping watch of ${name} in 5 s`,
    async (flushing) => {
      try {
        if (flushing) {
          await postKeepalive(stopWatchPath(id), {});
          afterKeepalive();
        } else await send();
      } finally {
        reset();
      }
    },
    reset,
    { deferred: true, doneLabel: `Stopped watching ${name}` },
  );
}

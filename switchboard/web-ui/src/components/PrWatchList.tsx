import { withUndo } from "../lib/undo";
import { usePrWatchAction, usePrWatches } from "../api/queries";
import type { PrWatch } from "../api/types";
import { ErrorNotice } from "./Notice";

/** "watching · checks passed · 2 open comments" (the CLI's wording). */
export function watchSummary(w: {
  state: string;
  stop_reason?: string | null;
  checks: string;
  open_comments: number;
  last_error?: string | null;
  judge_error?: string | null;
}): string {
  const parts = [
    w.state === "stopped" ? `stopped (${w.stop_reason})` : w.state,
    `checks ${w.checks}`,
    `${w.open_comments} open comment${w.open_comments === 1 ? "" : "s"}`,
  ];
  if (w.last_error && w.state !== "stopped") parts.push(`last error: ${w.last_error}`);
  if (w.judge_error && w.state !== "stopped") parts.push(w.judge_error);
  return parts.join(" · ");
}

function WatchRow({ watch }: { watch: PrWatch }) {
  const act = usePrWatchAction();
  return (
    <li>
      <div className="pr-watch-line">
        <a href={watch.url} target="_blank" rel="noreferrer">
          {watch.slug}#{watch.number}
        </a>{" "}
        <span className="muted small">{watchSummary(watch)}</span>
      </div>
      <div className="pr-watch-actions">
        {watch.state === "parked" && (
          <button
            type="button"
            disabled={act.isPending}
            aria-label={`Re-watch ${watch.slug}#${watch.number}`}
            onClick={() => act.mutate({ id: watch.id, verb: "rewatch" })}
          >
            Re-watch
          </button>
        )}
        <button
          type="button"
          disabled={act.isPending}
          aria-label={`Stop watching ${watch.slug}#${watch.number}`}
          onClick={() =>
            withUndo(
              `Stopped watching ${watch.slug}#${watch.number}`,
              () => act.mutate({ id: watch.id, verb: "stop" }),
              () => act.mutate({ id: watch.id, verb: "rewatch" }),
            )
          }
        >
          Stop
        </button>
      </div>
      {act.error && <ErrorNotice error={act.error} />}
    </li>
  );
}

/** The PRs Switchboard is watching (live watches). Nothing renders while there
 * are none. Titles and numbers are React text; the link is the PR's own URL
 * as the server stored it. */
export function PrWatchList() {
  const watches = usePrWatches();
  const rows = watches.data ?? [];
  if (rows.length === 0) return null;
  return (
    <section className="pr-watches" aria-labelledby="pr-watches-heading">
      <h3 id="pr-watches-heading">Watching</h3>
      <ul aria-label="Watched pull requests">
        {rows.map((w) => (
          <WatchRow key={w.id} watch={w} />
        ))}
      </ul>
    </section>
  );
}

// 083 S2: how old a page's snapshot is, and its Refresh. The server answers
// Integrations' GitHub rows and the Issues list from a snapshot a background
// refresher keeps: "As of 3 min ago · Refresh", and "Refreshing…" while a
// refresh runs. Fix round 1: a refresh that failed says so, "Couldn't
// refresh: <reason>. Retry", also when the snapshot was never filled.
import { fullStamp, relativeTime } from "../lib/chatTime";

export function SnapshotStatus({
  asOf,
  refreshing,
  refreshError,
  busy,
  onRefresh,
}: {
  asOf: string | null | undefined;
  refreshing: boolean;
  refreshError?: string | null;
  busy: boolean;
  onRefresh: () => void;
}) {
  const working = refreshing || busy;
  const age = asOf ? <span title={fullStamp(asOf)}>As of {relativeTime(asOf)}</span> : null;
  let action;
  if (working) {
    action = <span role="status">Refreshing…</span>;
  } else if (refreshError) {
    action = (
      <span role="status">
        Couldn't refresh: {refreshError.replace(/\.$/, "")}.{" "}
        <button type="button" className="snapshot-refresh" onClick={onRefresh}>
          Retry
        </button>
      </span>
    );
  } else if (asOf) {
    action = (
      <button type="button" className="snapshot-refresh" onClick={onRefresh}>
        Refresh
      </button>
    );
  } else {
    return null; // a server without the snapshot fields
  }
  return (
    <p className="muted small snapshot-status">
      {age}
      {age && " · "}
      {action}
    </p>
  );
}

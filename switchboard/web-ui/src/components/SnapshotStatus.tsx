// 083 S2: how old a page's snapshot is, and its Refresh. The server answers
// Integrations' GitHub rows and the Issues list from a snapshot a background
// refresher keeps: "As of 3 min ago · Refresh", and "Refreshing…" while it has
// never been filled or a refresh is running.
import { fullStamp, relativeTime } from "../lib/chatTime";

export function SnapshotStatus({
  asOf,
  refreshing,
  busy,
  onRefresh,
}: {
  asOf: string | null | undefined;
  refreshing: boolean;
  busy: boolean;
  onRefresh: () => void;
}) {
  const working = refreshing || busy;
  if (!asOf) {
    if (!refreshing) return null; // a server without the snapshot fields
    return (
      <p className="muted small snapshot-status" role="status">
        Refreshing…
      </p>
    );
  }
  return (
    <p className="muted small snapshot-status">
      <span title={fullStamp(asOf)}>As of {relativeTime(asOf)}</span>
      {" · "}
      {working ? (
        <span role="status">Refreshing…</span>
      ) : (
        <button type="button" className="snapshot-refresh" onClick={onRefresh}>
          Refresh
        </button>
      )}
    </p>
  );
}

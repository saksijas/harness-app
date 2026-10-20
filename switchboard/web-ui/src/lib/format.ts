import type { ApiEvent } from "../api/types";

/** "3m ago" from an ISO timestamp (seconds precision from the server). */
export function ago(iso: string, now: Date = new Date()): string {
  const seconds = Math.max(0, Math.round((now.getTime() - new Date(iso).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

function text(value: unknown): string {
  return typeof value === "string" ? value : "";
}

/** `alias: reason` for each well-formed {alias, reason} row. */
function reasons(rows: unknown): string[] {
  if (!Array.isArray(rows)) return [];
  return rows.flatMap((r) => {
    if (!r || typeof r !== "object") return [];
    const { alias, reason } = r as Record<string, unknown>;
    return typeof alias === "string" ? [`${alias}: ${text(reason)}`] : [];
  });
}

/** One line describing a run event for feeds and the overview. */
export function describeEvent(event: ApiEvent): string {
  const d = event.data;
  switch (event.kind) {
    case "run.message":
      return text(d.text);
    case "run.tool":
      return `${text(d.tool)}${d.summary ? `: ${text(d.summary)}` : ""}`;
    case "run.status":
      return `status → ${text(d.status)}${d.error_kind ? ` (${text(d.error_kind)})` : ""}`;
    case "run.created":
      return `run created (${text(d.runtime)}, ${text(d.account)})`;
    case "run.interrupted":
      return "interrupted";
    case "run.session":
      return "session started";
    // M3c: which account a run got, and "retry on another account".
    case "run.account_chosen": {
      const skipped = [...reasons(d.refused), ...reasons(d.over_limit)];
      const base = `account ${text(d.account)} chosen`;
      return skipped.length ? `${base} (skipped ${skipped.join("; ")})` : base;
    }
    case "run.account_switched":
      return `moved from ${text(d.from)} to ${text(d.to)} (${
        d.session_kept === true ? "session kept" : "fresh session with a handoff"
      })`;
    case "run.account_switch_refused":
      return `retry on another account refused: ${text(d.reason)}`;
    case "run.session_not_copied":
      return `session not copied: ${text(d.reason)}`;
    case "orchestrator.tool":
      return `${text(d.tool)} ${text(d.summary)}`.trim();
    default:
      return event.kind;
  }
}

// Pair Task 17: from components/InboxList.tsx (the Inbox, the Tasks list and the card say it)
/** "8:00 PM", "tomorrow 8:00 AM" or "Sat 8:00 AM". */
export function until(when: Date, now: Date = new Date()): string {
  const time = when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const days = Math.round(
    (new Date(when.getFullYear(), when.getMonth(), when.getDate()).getTime() -
      new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()) /
      86_400_000,
  );
  if (days <= 0) return time;
  if (days === 1) return `tomorrow ${time}`;
  return `${when.toLocaleDateString([], { weekday: "short" })} ${time}`;
}
// end Pair Task 17

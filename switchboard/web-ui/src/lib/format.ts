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
    case "orchestrator.tool":
      return `${text(d.tool)} ${text(d.summary)}`.trim();
    default:
      return event.kind;
  }
}

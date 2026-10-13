// P1 Task 5: the one capacity view (core/capacity_view.py), one row per account.
import type { Capacity } from "../api/types";

type Row = Capacity["capacity"][number];

/** A reading older than this is shown as "stale", not as percents (the
 * server's capacity.USAGE_FRESH, 6 hours). */
export const USAGE_FRESH_S = 6 * 3600;

const age = (s: number): string => (s < 3600 ? `${Math.floor(s / 60)}m` : `${Math.floor(s / 3600)}h`);

function windowText(w: Row["windows"][number]): string {
  const pct = w.used_percent === null ? "?" : `${w.used_percent}%`;
  if (!w.resets_at) return `${w.kind} ${pct}`;
  const when = new Date(w.resets_at);
  if (Number.isNaN(when.getTime())) return `${w.kind} ${pct}`;
  const at =
    w.kind === "session"
      ? `resets ${when.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "UTC" })}`
      : when.toLocaleDateString("en-US", { weekday: "short", timeZone: "UTC" });
  return `${w.kind} ${pct} (${at})`;
}

/** Usage of every account, Claude and Codex alike. Same wording as Telegram
 * `/status`: percents and when they reset, or "stale 7h" for an old reading. */
export function AccountsCapacity({ rows }: { rows: Row[] }) {
  if (rows.length === 0) return null;
  return (
    <ul className="accounts-capacity" aria-label="Account capacity">
      {rows.map((a) => {
        const old = a.usage_age_s !== null && a.usage_age_s > USAGE_FRESH_S;
        const none = a.usage_age_s === null || a.windows.length === 0;
        return (
          <li key={a.alias} data-stale={old ? "true" : "false"}>
            <strong className="nowrap">{a.alias}</strong>
            <span className="muted small">
              {" · "}
              {a.runtime}
              {a.state === "ready" || a.state === "not checked" ? "" : ` · ${a.state}`}
              {" · "}
              {none
                ? "no usage yet"
                : old
                  ? `stale ${age(a.usage_age_s as number)}`
                  : `${a.windows.map(windowText).join(" · ")} · ${age(a.usage_age_s as number)} old`}
            </span>
          </li>
        );
      })}
    </ul>
  );
}
// end P1 Task 5

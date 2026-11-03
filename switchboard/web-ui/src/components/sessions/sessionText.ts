// 051 Task 4 (spec 2026-11-03-051 §8): the chat sessions sidebar's pure pieces.

export const NEW_SESSION = "New session";
const TITLE_CHARS = 60;

export interface SessionLike {
  title: string;
  last_at: string;
  archived_at: string | null;
  current: boolean;
}

export type DayLabel = "Today" | "Yesterday" | "This week" | "Older";
const LABELS: DayLabel[] = ["Today", "Yesterday", "This week", "Older"];

/** "New session" for a session with no title yet; else at most 60 characters. */
export function displayTitle(title: string): string {
  const t = title.trim();
  if (!t) return NEW_SESSION;
  return t.length > TITLE_CHARS ? `${t.slice(0, TITLE_CHARS - 1)}…` : t;
}

/** The dot on the session Telegram talks to: the current one, never archived. */
export function isCurrentDot(s: Pick<SessionLike, "current" | "archived_at">): boolean {
  return s.current && !s.archived_at;
}

function dayLabel(at: Date, now: Date): DayLabel {
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const day = 24 * 60 * 60 * 1000;
  const t = at.getTime();
  if (t >= today) return "Today";
  if (t >= today - day) return "Yesterday";
  // the last seven days counting today (local days; a DST day is close enough)
  if (t >= today - 6 * day) return "This week";
  return "Older";
}

/** The sidebar: active sessions in day groups by `last_at` (local time; rows
 * come newest first and keep their order), archived ones apart; both
 * filtered by `query` over the shown title, any case. */
export function groupByDay<T extends SessionLike>(
  rows: T[],
  now: Date,
  query: string,
): { groups: { label: DayLabel; rows: T[] }[]; archived: T[] } {
  const q = query.trim().toLowerCase();
  const hit = (r: T) => !q || displayTitle(r.title).toLowerCase().includes(q);
  const by = new Map<DayLabel, T[]>();
  const archived: T[] = [];
  for (const r of rows) {
    if (!hit(r)) continue;
    if (r.archived_at) {
      archived.push(r);
      continue;
    }
    const label = dayLabel(new Date(r.last_at), now);
    by.set(label, [...(by.get(label) ?? []), r]);
  }
  return {
    groups: LABELS.filter((l) => by.has(l)).map((label) => ({ label, rows: by.get(label) ?? [] })),
    archived,
  };
}

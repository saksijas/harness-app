import { dayKey, dayLabel } from "./chatTime";

/** The chat thread as rows: day separators, an unread divider, and the
 * messages and cards with their grouping flags. Pure: no DOM, no React. */

export const GROUP_WINDOW_MS = 5 * 60_000;
export const FOLD_LINES = 14;
const CHARS_PER_LINE = 80;

export interface Entry {
  key: string;
  /** ISO instant. */
  at: string;
  /** mine = the operator, theirs = the orchestrator, card = a prompt card. */
  sender: "mine" | "theirs" | "card" | "notice"; // repolish Task 18: notice
  text?: string;
  /** A card the operator still has to answer. */
  waiting?: boolean;
  /** Your message the server has not confirmed yet. */
  local?: boolean;
  /** An orchestrator reply the operator has not seen. */
  unread?: boolean;
}

export interface DayRow {
  type: "day";
  key: string;
  dayKey: string;
  label: string;
  open: boolean;
  count: number;
}
export interface UnreadRow {
  type: "unread";
  key: "unread";
  count: number;
}
export interface EntryRow<E extends Entry = Entry> {
  type: "entry";
  key: string;
  entry: E;
  /** First bubble of a group: it carries the sender label. */
  first: boolean;
  /** Last bubble of a group: it carries the time. */
  last: boolean;
}
export type Row<E extends Entry = Entry> = DayRow | UnreadRow | EntryRow<E>;

export interface BuildOptions {
  tz?: string;
  locale?: string | string[];
  /** The current instant (ISO); today is the local day of it. */
  now: string;
  /** The reader's own open (true) or closed (false) choices, by day key. */
  toggled?: Record<string, boolean>;
}

function sorted<E extends Entry>(entries: E[]): E[] {
  return entries
    .map((entry, index) => ({ entry, index }))
    .sort((a, b) =>
      a.entry.at < b.entry.at ? -1 : a.entry.at > b.entry.at ? 1 : a.index - b.index,
    )
    .map(({ entry }) => entry);
}

/** Days that start open: today, the latest day with anything in it, and any
 * day holding an unread reply or a waiting approval. */
export function defaultOpenDays(ordered: Entry[], today: string, tz?: string): Set<string> {
  const open = new Set<string>([today]);
  // The latest day with anything the server has: a message you just sent
  // (not confirmed yet) must not fold yesterday's conversation away.
  const confirmed = ordered.findLast((e) => !e.local);
  if (confirmed) open.add(dayKey(confirmed.at, tz));
  const last = ordered.at(-1);
  if (last) open.add(dayKey(last.at, tz));
  for (const e of ordered) {
    if (e.unread || e.waiting) open.add(dayKey(e.at, tz));
  }
  return open;
}

/** Separators, the unread divider and grouping flags. Entries of a closed
 * day are left out (its separator keeps the count). */
export function buildRows<E extends Entry>(entries: E[], opts: BuildOptions): Row<E>[] {
  const ordered = sorted(entries);
  const today = dayKey(opts.now, opts.tz);
  const open = defaultOpenDays(ordered, today, opts.tz);
  for (const [day, value] of Object.entries(opts.toggled ?? {})) {
    if (value) open.add(day);
    else open.delete(day);
  }
  const firstUnread = ordered.find((e) => e.sender === "theirs" && e.unread);
  const unreadCount = ordered.filter((e) => e.sender === "theirs" && e.unread).length;

  const rows: Row<E>[] = [];
  let day = "";
  let previous: E | null = null;
  let previousRow: EntryRow<E> | null = null;
  const counts = new Map<string, number>();
  // Cards are not messages: the count on a separator is chat messages only.
  for (const e of ordered) {
    if (e.sender === "card") continue;
    counts.set(dayKey(e.at, opts.tz), (counts.get(dayKey(e.at, opts.tz)) ?? 0) + 1);
  }

  for (const e of ordered) {
    const key = dayKey(e.at, opts.tz);
    if (key !== day) {
      day = key;
      previous = null;
      previousRow = null;
      rows.push({
        type: "day",
        key: `day:${key}`,
        dayKey: key,
        label: dayLabel(key, today, opts.locale),
        open: open.has(key),
        count: counts.get(key) ?? 0,
      });
    }
    if (!open.has(key)) continue;
    let divided = false;
    if (firstUnread && e === firstUnread) {
      rows.push({ type: "unread", key: "unread", count: unreadCount });
      divided = true;
    }
    const joins =
      !divided &&
      previous !== null &&
      previous.sender === e.sender &&
      e.sender !== "card" &&
      e.sender !== "notice" &&
      Date.parse(e.at) - Date.parse(previous.at) <= GROUP_WINDOW_MS;
    const row: EntryRow<E> = { type: "entry", key: e.key, entry: e, first: !joins, last: true };
    if (joins && previousRow) previousRow.last = false;
    rows.push(row);
    previous = e;
    previousRow = row;
  }
  return rows;
}

/** About how many lines a text takes: its own lines, long ones wrapped. */
export function foldLines(text: string): number {
  return text
    .split("\n")
    .reduce((sum, line) => sum + Math.max(1, Math.ceil(line.length / CHARS_PER_LINE)), 0);
}

/** Fold past about 14 lines, unless the message is one that must stay open. */
export function shouldFold(text: string, isProtected: boolean): boolean {
  return !isProtected && foldLines(text) > FOLD_LINES;
}

/** Never folded: the newest reply, your newest message, and every card. */
export function foldProtected(entries: Entry[]): Set<string> {
  const keep = new Set<string>();
  const ordered = sorted(entries);
  for (const sender of ["mine", "theirs"] as const) {
    const newest = ordered.findLast((e) => e.sender === sender);
    if (newest) keep.add(newest.key);
  }
  for (const e of ordered) if (e.sender === "card") keep.add(e.key);
  return keep;
}

export type Opening = { kind: "bottom" } | { kind: "unread"; key: string };

/** Where the chat opens: at the first unread reply, else at the newest. */
export function openingTarget(entries: Entry[]): Opening {
  const first = sorted(entries).find((e) => e.sender === "theirs" && e.unread);
  return first ? { kind: "unread", key: first.key } : { kind: "bottom" };
}

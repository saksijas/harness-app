/** Local times and calendar days for the chat. A day is the reader's local
 * calendar day (never the UTC date in the ISO string); "yesterday" and "a
 * day later" are calendar arithmetic on the date, never "24 hours", so the
 * 23- and 25-hour days at a DST change are still one day each. `tz` and
 * `locale` default to the browser's; tests pass them. */

const dayFormats = new Map<string, Intl.DateTimeFormat>();

function dayFormat(tz: string | undefined): Intl.DateTimeFormat {
  const id = tz ?? "";
  let f = dayFormats.get(id);
  if (!f) {
    // en-CA formats as YYYY-MM-DD.
    f = new Intl.DateTimeFormat("en-CA", {
      timeZone: tz,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    });
    dayFormats.set(id, f);
  }
  return f;
}

/** The local calendar day of an instant, as `YYYY-MM-DD`. */
export function dayKey(iso: string, tz?: string): string {
  return dayFormat(tz).format(new Date(iso));
}

function utcOf(key: string): Date {
  const [y, m, d] = key.split("-").map(Number) as [number, number, number];
  return new Date(Date.UTC(y, m - 1, d));
}

/** The day `n` calendar days from `key`. */
export function addDays(key: string, n: number): string {
  const date = utcOf(key);
  date.setUTCDate(date.getUTCDate() + n);
  return date.toISOString().slice(0, 10);
}

/** `HH:MM` in the reader's locale and time zone. */
export function clock(iso: string, locale?: string | string[], tz?: string): string {
  return new Intl.DateTimeFormat(locale, {
    hour: "2-digit",
    minute: "2-digit",
    timeZone: tz,
  }).format(new Date(iso));
}

/** The full local date and time, for a tooltip. */
export function fullStamp(iso: string, locale?: string | string[], tz?: string): string {
  return new Intl.DateTimeFormat(locale, {
    dateStyle: "full",
    timeStyle: "short",
    timeZone: tz,
  }).format(new Date(iso));
}

/** "Today", "Yesterday" or the date ("Sat, 3 Oct", with the year when it is
 * not this year's). `today` is a day key. */
export function dayLabel(key: string, today: string, locale?: string | string[]): string {
  if (key === today) return "Today";
  if (key === addDays(today, -1)) return "Yesterday";
  const sameYear = key.slice(0, 4) === today.slice(0, 4);
  return new Intl.DateTimeFormat(locale, {
    weekday: "short",
    day: "numeric",
    month: "short",
    year: sameYear ? undefined : "numeric",
    timeZone: "UTC", // the key is already a calendar date
  }).format(utcOf(key));
}

// repolish Task 7
/** A list row's age: "just now", "4 min ago", "2 h ago", then the weekday
 * ("Mon") within a week, then the date. "" for an unparsable stamp. The
 * absolute time belongs in the row's `title` (use `fullStamp`). */
export function relativeTime(
  iso: string,
  now: Date = new Date(),
  locale?: string | string[],
  tz?: string,
): string {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  const minutes = Math.floor((now.getTime() - t) / 60_000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 24 * 60) return `${Math.floor(minutes / 60)} h ago`;
  const recent = minutes < 7 * 24 * 60;
  const opts: Intl.DateTimeFormatOptions = recent
    ? { weekday: "short", timeZone: tz }
    : { day: "numeric", month: "short", timeZone: tz };
  return new Intl.DateTimeFormat(locale, opts).format(new Date(t));
}
// end repolish Task 7

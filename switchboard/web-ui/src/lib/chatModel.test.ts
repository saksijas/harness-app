// @vitest-environment node
/*
 * Grouping, day collapse, fold rules and the opening position. Failure modes
 * written down first:
 * 1. a group runs across a different sender, an approval card, the unread
 *    divider, a gap over five minutes or a local midnight;
 * 2. the sender label or the time repeats on every bubble of a group;
 * 3. a day collapses while it holds today, the latest active day, an unread
 *    message or a waiting approval (the morning after a long session shows
 *    only collapsed headers);
 * 4. an unread or waiting day collapses again after the reader opened it, or
 *    a day the reader folded away re-opens by itself;
 * 5. a long message folds although it is the newest reply, your newest
 *    message or an approval card; a short one folds at all; the 14-line
 *    boundary is off by one;
 * 6. the chat opens at the oldest message, or at the bottom although there
 *    are unread replies.
 */
import { expect, test } from "vitest";
import {
  type Entry,
  GROUP_WINDOW_MS,
  buildRows,
  foldLines,
  foldProtected,
  openingTarget,
  shouldFold,
} from "./chatModel";

const TZ = "Europe/Sarajevo";
const NOW = "2026-10-07T12:00:00Z"; // 14:00 local, 7 October

let n = 0;
function e(at: string, sender: Entry["sender"], extra: Partial<Entry> = {}): Entry {
  n += 1;
  return { key: `k${n}`, at, sender, text: `t${n}`, ...extra };
}
const opts = (extra = {}) => ({ tz: TZ, now: NOW, ...extra });
const entryRows = (rows: ReturnType<typeof buildRows>) =>
  rows.flatMap((r) => (r.type === "entry" ? [r] : []));

test("consecutive messages from one sender within five minutes form one group", () => {
  const a = e("2026-10-07T10:00:00Z", "mine");
  const b = e("2026-10-07T10:04:59Z", "mine");
  const c = e("2026-10-07T10:09:58Z", "mine"); // 4:59 after b: still the group
  const rows = entryRows(buildRows([a, b, c], opts()));
  expect(rows.map((r) => [r.first, r.last])).toEqual([
    [true, false],
    [false, false],
    [false, true],
  ]);
});

test("the group window is five minutes, to the millisecond", () => {
  const a = e("2026-10-07T10:00:00.000Z", "theirs");
  const inside = e(new Date(Date.parse(a.at) + GROUP_WINDOW_MS).toISOString(), "theirs");
  const outside = e(new Date(Date.parse(a.at) + GROUP_WINDOW_MS + 1).toISOString(), "theirs");
  expect(entryRows(buildRows([a, inside], opts())).map((r) => r.first)).toEqual([true, false]);
  expect(entryRows(buildRows([a, outside], opts())).map((r) => r.first)).toEqual([true, true]);
});

test("another sender, or a card, ends a group", () => {
  const rows = entryRows(
    buildRows(
      [
        e("2026-10-07T10:00:00Z", "mine"),
        e("2026-10-07T10:01:00Z", "theirs"),
        e("2026-10-07T10:02:00Z", "theirs"),
        e("2026-10-07T10:03:00Z", "card"),
        e("2026-10-07T10:04:00Z", "theirs"),
      ],
      opts(),
    ),
  );
  expect(rows.map((r) => [r.first, r.last])).toEqual([
    [true, true], // mine
    [true, false], // theirs, then another theirs
    [false, true],
    [true, true], // the card is a group of its own
    [true, true], // theirs after the card starts afresh
  ]);
});

test("a group never runs across local midnight, although the gap is a minute", () => {
  // 21:59:30Z = 23:59:30 local; 22:00:30Z = 00:00:30 the next local day.
  const rows = buildRows(
    [e("2026-10-07T21:59:30Z", "mine"), e("2026-10-07T22:00:30Z", "mine")],
    opts({ now: "2026-10-08T08:00:00Z", toggled: { "2026-10-07": true } }),
  );
  expect(rows.filter((r) => r.type === "day").map((r) => r.dayKey)).toEqual([
    "2026-10-07",
    "2026-10-08",
  ]);
  expect(entryRows(rows).map((r) => [r.first, r.last])).toEqual([
    [true, true],
    [true, true],
  ]);
});

test("a day that is 25 hours long is still one separator (clocks going back)", () => {
  const rows = buildRows(
    [
      e("2026-11-01T04:10:00Z", "mine"), // 00:10 EDT
      e("2026-11-01T06:40:00Z", "mine"), // 01:40 EST, the repeated hour
      e("2026-11-02T04:50:00Z", "mine"), // 23:50 EST, still 1 November
    ],
    { tz: "America/New_York", now: "2026-11-02T15:00:00Z" },
  );
  const days = rows.filter((r) => r.type === "day");
  expect(days.map((d) => [d.dayKey, d.count])).toEqual([["2026-11-01", 3]]);
});

test("the unread divider sits before the first unread entry and splits the group", () => {
  const rows = buildRows(
    [
      e("2026-10-07T10:00:00Z", "theirs"),
      e("2026-10-07T10:01:00Z", "theirs", { unread: true }),
      e("2026-10-07T10:02:00Z", "theirs", { unread: true }),
    ],
    opts(),
  );
  const kinds = rows.map((r) => r.type);
  expect(kinds).toEqual(["day", "entry", "unread", "entry", "entry"]);
  const divider = rows.find((r) => r.type === "unread");
  expect(divider).toMatchObject({ count: 2 });
  expect(entryRows(rows).map((r) => [r.first, r.last])).toEqual([
    [true, true],
    [true, false],
    [false, true],
  ]);
});

test("old days collapse; today, the latest active day, unread and waiting days stay open", () => {
  const days = {
    old: e("2026-09-20T10:00:00Z", "mine"),
    oldUnread: e("2026-09-25T10:00:00Z", "theirs", { unread: true }),
    oldWaiting: e("2026-09-28T10:00:00Z", "card", { waiting: true }),
    quiet: e("2026-10-01T10:00:00Z", "mine"),
    latest: e("2026-10-03T10:00:00Z", "theirs"), // the latest active day, not today
  };
  const rows = buildRows(Object.values(days), opts());
  const open = Object.fromEntries(
    rows.filter((r) => r.type === "day").map((r) => [r.dayKey, r.open]),
  );
  expect(open).toEqual({
    "2026-09-20": false,
    "2026-09-25": true, // unread
    "2026-09-28": true, // a waiting approval
    "2026-10-01": false,
    "2026-10-03": true, // the latest active day
  });
  // A collapsed day shows its header and no entries.
  const shown = entryRows(rows).map((r) => r.entry.key);
  expect(shown).not.toContain(days.old.key);
  expect(shown).not.toContain(days.quiet.key);
  expect(shown).toContain(days.latest.key);
});

test("today stays open even when an older day is the latest with messages", () => {
  const rows = buildRows(
    [e("2026-10-05T10:00:00Z", "mine"), e("2026-10-07T09:00:00Z", "theirs")],
    opts(),
  );
  const open = rows.filter((r) => r.type === "day").map((r) => r.open);
  expect(open).toEqual([false, true]);
});

test("a message you just sent does not fold yesterday's conversation away", () => {
  const rows = buildRows(
    [
      e("2026-10-06T10:00:00Z", "theirs"),
      e("2026-10-07T09:00:00Z", "mine", { local: true }), // sent now, not confirmed
    ],
    opts(),
  );
  expect(rows.filter((r) => r.type === "day").map((r) => r.open)).toEqual([true, true]);
});

test("the count on a separator is chat messages, not cards", () => {
  const rows = buildRows(
    [
      e("2026-10-07T09:00:00Z", "mine"),
      e("2026-10-07T09:01:00Z", "card"),
      e("2026-10-07T09:02:00Z", "theirs"),
    ],
    opts(),
  );
  expect(rows.find((r) => r.type === "day")).toMatchObject({ count: 2 });
});

test("the reader's own toggles win over the defaults", () => {
  const items = [e("2026-10-01T10:00:00Z", "mine"), e("2026-10-07T09:00:00Z", "theirs", { unread: true })];
  const rows = buildRows(items, opts({ toggled: { "2026-10-01": true, "2026-10-07": false } }));
  const open = rows.filter((r) => r.type === "day").map((r) => [r.dayKey, r.open]);
  expect(open).toEqual([
    ["2026-10-01", true],
    ["2026-10-07", false],
  ]);
});

test("a collapsed day with a waiting approval cannot be folded away by default", () => {
  const rows = buildRows(
    [e("2026-09-01T10:00:00Z", "card", { waiting: true }), e("2026-10-07T09:00:00Z", "theirs")],
    opts(),
  );
  expect(rows.filter((r) => r.type === "day").map((r) => r.open)).toEqual([true, true]);
});

test("fold rule: about 14 lines, counted with wrapping", () => {
  const lines = (k: number) => Array.from({ length: k }, (_, i) => `line ${i}`).join("\n");
  expect(foldLines(lines(14))).toBe(14);
  expect(shouldFold(lines(14), false)).toBe(false);
  expect(shouldFold(lines(15), false)).toBe(true);
  // One very long paragraph wraps over many lines.
  expect(foldLines("x ".repeat(2000))).toBeGreaterThan(14);
  expect(shouldFold("x ".repeat(2000), false)).toBe(true);
  // Blank lines count; a short message never folds.
  expect(shouldFold("ok", false)).toBe(false);
  expect(shouldFold(`${lines(8)}\n\n\n\n\n\n\n\nend`, false)).toBe(true);
});

test("fold rule: never the newest reply, your newest message or a card", () => {
  const long = Array.from({ length: 30 }, (_, i) => `l${i}`).join("\n");
  const items = [
    e("2026-10-07T08:00:00Z", "mine", { text: long }),
    e("2026-10-07T08:01:00Z", "theirs", { text: long }),
    e("2026-10-07T09:00:00Z", "mine", { text: long }),
    e("2026-10-07T09:01:00Z", "theirs", { text: long }),
    e("2026-10-07T09:02:00Z", "card", { text: long }),
  ];
  const keep = foldProtected(items);
  expect([...keep]).toEqual([items[2]!.key, items[3]!.key, items[4]!.key]);
  expect(shouldFold(long, keep.has(items[0]!.key))).toBe(true);
  expect(shouldFold(long, keep.has(items[3]!.key))).toBe(false);
});

test("opening position: the unread divider when there are unread replies, else the bottom", () => {
  const read = [e("2026-10-07T08:00:00Z", "theirs"), e("2026-10-07T08:01:00Z", "mine")];
  expect(openingTarget(read)).toEqual({ kind: "bottom" });
  expect(openingTarget([])).toEqual({ kind: "bottom" });
  const unread = [read[0]!, e("2026-10-07T09:00:00Z", "theirs", { unread: true }), e("2026-10-07T09:01:00Z", "theirs", { unread: true })];
  expect(openingTarget(unread)).toEqual({ kind: "unread", key: unread[1]!.key });
  // Unread cards or your own messages are not "unread replies".
  expect(openingTarget([e("2026-10-07T09:00:00Z", "mine", { unread: false })])).toEqual({ kind: "bottom" });
});

// @vitest-environment node
/*
 * Local times and day boundaries. Failure modes written down first:
 * 1. a day is cut from the UTC string, so a message at 00:30 local lands on
 *    the previous day (the old `created_at.slice(11, 16)` bug);
 * 2. a day is found by subtracting 24 hours, which is wrong on the two DST
 *    nights (23 and 25 hours long);
 * 3. "Yesterday" is wrong across a DST change or a year end;
 * 4. the clock is shown in UTC, or without the reader's 12/24 h locale.
 */
import { expect, test } from "vitest";
import { addDays, clock, dayKey, dayLabel, fullStamp } from "./chatTime";

const SARAJEVO = "Europe/Sarajevo"; // UTC+2 in October, UTC+1 in winter
const NEW_YORK = "America/New_York"; // DST ends 2026-11-01, starts 2026-03-08

test("a message just after local midnight belongs to the new local day", () => {
  expect(dayKey("2026-10-07T21:59:59Z", SARAJEVO)).toBe("2026-10-07");
  expect(dayKey("2026-10-07T22:00:00Z", SARAJEVO)).toBe("2026-10-08");
  // The UTC date is the 7th, the local date is the 8th.
  expect(dayKey("2026-10-07T22:30:00Z", SARAJEVO)).toBe("2026-10-08");
  expect(dayKey("2026-10-07T22:30:00Z", "UTC")).toBe("2026-10-07");
});

test("the clock is local, in the reader's locale", () => {
  expect(clock("2026-10-07T22:30:00Z", "en-GB", SARAJEVO)).toBe("00:30");
  expect(clock("2026-10-07T22:30:00Z", "en-GB", "UTC")).toBe("22:30");
  expect(clock("2026-10-07T22:30:00Z", "en-US", NEW_YORK)).toBe("06:30 PM");
  expect(fullStamp("2026-10-07T22:30:00Z", "en-GB", SARAJEVO)).toContain("00:30");
});

test("the 25-hour day when clocks go back stays one day", () => {
  // 2026-11-01 in New York: 00:00 EDT (04:00Z) to 24:00 EST (05:00Z next day).
  expect(dayKey("2026-11-01T03:59:00Z", NEW_YORK)).toBe("2026-10-31");
  expect(dayKey("2026-11-01T04:00:00Z", NEW_YORK)).toBe("2026-11-01");
  expect(dayKey("2026-11-01T06:30:00Z", NEW_YORK)).toBe("2026-11-01"); // 01:30 EST, the repeated hour
  expect(dayKey("2026-11-02T04:59:00Z", NEW_YORK)).toBe("2026-11-01"); // 23:59 EST
  expect(dayKey("2026-11-02T05:00:00Z", NEW_YORK)).toBe("2026-11-02");
});

test("the 23-hour day when clocks go forward stays one day", () => {
  // 2026-03-08 in New York: 00:00 EST (05:00Z) to 24:00 EDT (04:00Z next day).
  expect(dayKey("2026-03-08T04:59:00Z", NEW_YORK)).toBe("2026-03-07");
  expect(dayKey("2026-03-08T05:00:00Z", NEW_YORK)).toBe("2026-03-08");
  expect(dayKey("2026-03-09T03:59:00Z", NEW_YORK)).toBe("2026-03-08"); // 23:59 EDT
  expect(dayKey("2026-03-09T04:00:00Z", NEW_YORK)).toBe("2026-03-09");
});

test("calendar days add by date, not by 24 hours", () => {
  expect(addDays("2026-03-08", 1)).toBe("2026-03-09");
  expect(addDays("2026-11-01", -1)).toBe("2026-10-31");
  expect(addDays("2026-12-31", 1)).toBe("2027-01-01");
  expect(addDays("2028-02-28", 1)).toBe("2028-02-29");
});

test("day labels: Today, Yesterday, then the date, across DST and a year end", () => {
  expect(dayLabel("2026-10-07", "2026-10-07", "en-GB")).toBe("Today");
  expect(dayLabel("2026-10-06", "2026-10-07", "en-GB")).toBe("Yesterday");
  expect(dayLabel("2026-03-08", "2026-03-09", "en-GB")).toBe("Yesterday"); // the 23-hour day
  expect(dayLabel("2026-11-01", "2026-11-02", "en-GB")).toBe("Yesterday"); // the 25-hour day
  expect(dayLabel("2026-12-31", "2027-01-01", "en-GB")).toBe("Yesterday");
  expect(dayLabel("2026-10-03", "2026-10-07", "en-GB")).toMatch(/Sat.*3.*Oct/);
  // A different year carries the year.
  expect(dayLabel("2025-12-31", "2026-10-07", "en-GB")).toMatch(/2025/);
});

/*
 * CapacityBar shows how much of an account's limit is left.
 *
 * Failure modes, written before the component:
 * 1. the fill shows % used instead of % left;
 * 2. the pace word is wrong at the edges (just inside / outside the dead band),
 *    or appears for a window whose length we do not know;
 * 3. the reset time shows in UTC, not the viewer's time zone;
 * 4. a stale reading looks as fresh as a live one, or says nothing about its age;
 * 5. an account with no reading prints "NaN%" or "Invalid Date";
 * 6. a screen reader gets no value for the bar;
 * 7. a reading older than its own reset keeps a pace word.
 */
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeAll, expect, test } from "vitest";
import {
  CapacityBar,
  CapacityStrip,
  ageText,
  stateWord,
  formatReset,
  paceOf,
  type CapacityAccount,
} from "./CapacityBar";

// A zone far from UTC, so "local time" cannot pass by accident.
beforeAll(() => {
  process.env.TZ = "Asia/Tokyo";
});
afterEach(cleanup);

const NOW = new Date("2026-10-20T12:00:00Z");
const H = 3600_000;
const iso = (ms: number) => new Date(NOW.getTime() + ms).toISOString();

const acct = (over: Partial<CapacityAccount> = {}): CapacityAccount => ({
  alias: "claude-a",
  runtime: "claude",
  state: "ready",
  cooldown_until: null,
  usage_age_s: 0,
  windows: [{ kind: "session", used_percent: 42, resets_at: iso(2.5 * H), age_s: 0 }],
  ...over,
});

test("pace: used share against the share of the window that has passed", () => {
  // session is 5 h; 2.5 h to reset = 50% passed
  const at = (used: number) => paceOf({ kind: "session", used_percent: used, resets_at: iso(2.5 * H) }, NOW);
  expect(at(50)?.word).toBe("On pace");
  expect(at(55)?.word).toBe("On pace"); // the edge of the dead band
  expect(at(56)?.word).toBe("Ahead of pace");
  expect(at(45)?.word).toBe("On pace");
  expect(at(44)?.word).toBe("Under pace");
  expect(at(50)?.passed).toBeCloseTo(0.5);
  // weekly is 7 d
  const week = paceOf({ kind: "weekly", used_percent: 10, resets_at: iso(3.5 * 24 * H) }, NOW);
  expect(week?.passed).toBeCloseTo(0.5);
  expect(week?.word).toBe("Under pace");
});

test("pace is left out when it cannot be known", () => {
  expect(paceOf({ kind: "monthly", used_percent: 10, resets_at: iso(H) }, NOW)).toBeNull();
  expect(paceOf({ kind: "session", used_percent: null, resets_at: iso(H) }, NOW)).toBeNull();
  expect(paceOf({ kind: "session", used_percent: 10, resets_at: null }, NOW)).toBeNull();
  expect(paceOf({ kind: "session", used_percent: 10, resets_at: "soon" }, NOW)).toBeNull();
  // the window already reset: the reading is from before it
  expect(paceOf({ kind: "session", used_percent: 10, resets_at: iso(-H) }, NOW)).toBeNull();
  // more than a whole window away: clamp, never a negative share
  expect(paceOf({ kind: "session", used_percent: 10, resets_at: iso(9 * H) }, NOW)?.passed).toBe(0);
});

test("reset time is in the viewer's local time zone", () => {
  // 14:00 UTC is 23:00 in Tokyo
  const at = "2026-10-20T14:00:00Z";
  expect(formatReset(at, NOW)).toMatch(/^resets (11:00 PM|23:00)$/);
  // 23:30 UTC is 08:30 the next morning in Tokyo
  expect(formatReset("2026-10-20T23:30:00Z", NOW)).toMatch(/^resets tomorrow /);
  expect(formatReset(null, NOW)).toBeNull();
  expect(formatReset("soon", NOW)).toBeNull();
});

test("a reset that has passed says so; the next day says tomorrow; the meter text carries staleness", () => {
  expect(formatReset(iso(-H), NOW)).toBe("has reset");
  const tomorrow = new Date(NOW);
  tomorrow.setDate(tomorrow.getDate() + 1);
  expect(formatReset(tomorrow.toISOString(), NOW)).toMatch(/^resets tomorrow /);
  expect(formatReset(iso(80 * H), NOW)).toMatch(/^resets (Mon|Tue|Wed|Thu|Fri|Sat|Sun) /);
  const stale = acct({ windows: [{ kind: "session", used_percent: 42, resets_at: iso(2.5 * H), age_s: 7 * 3600 }] });
  render(<CapacityBar account={stale} now={NOW} />);
  expect(screen.getByRole("meter")).toHaveAttribute("aria-valuetext", expect.stringContaining("updated 7 h ago"));
});

test("age text", () => {
  expect(ageText(30)).toBe("just now");
  expect(ageText(20 * 60)).toBe("20 min ago");
  expect(ageText(7 * 3600 + 5)).toBe("7 h ago");
  expect(ageText(50 * 3600)).toBe("2 d ago");
});

test("the fill is the share left, and the hairline is the share of the window gone", () => {
  render(<CapacityBar account={acct()} now={NOW} />);
  const bar = screen.getByRole("meter");
  expect(bar).toHaveAttribute("aria-valuenow", "58");
  expect(bar).toHaveAccessibleName("claude-a session left");
  expect(bar).toHaveAttribute("aria-valuetext", expect.stringContaining("58% left"));
  expect(bar.querySelector("[data-fill]")).toHaveStyle({ width: "58%" });
  expect(bar.querySelector("[data-passed]")).toHaveStyle({ left: "50%" });
  expect(screen.getByText("58% left")).toBeInTheDocument();
  // 42% used against 50% of the time gone: under pace
  expect(screen.getByText("Under pace")).toBeInTheDocument();
});

test("ahead of pace gets the attention level, and over 100% used is an empty bar", () => {
  render(<CapacityBar account={acct({ windows: [{ kind: "session", used_percent: 130, resets_at: iso(2.5 * H), age_s: 0 }] })} now={NOW} />);
  expect(screen.getByRole("meter")).toHaveAttribute("aria-valuenow", "0");
  expect(screen.getByText("0% left")).toBeInTheDocument();
  expect(screen.getByText("Ahead of pace")).toBeInTheDocument();
  expect(screen.getByTestId("capacity-bar")).toHaveAttribute("data-level", "low");
});

test("a stale reading is dimmed and says how old it is", () => {
  const stale = acct({
    alias: "claude-b",
    usage_age_s: 7 * 3600,
    windows: [{ kind: "session", used_percent: 42, resets_at: iso(2.5 * H), age_s: 7 * 3600 }],
  });
  render(<CapacityBar account={stale} now={NOW} />);
  expect(screen.getByTestId("capacity-bar")).toHaveAttribute("data-stale", "true");
  expect(screen.getByText("updated 7 h ago")).toBeInTheDocument();
  // no pace claim from an old reading
  expect(screen.queryByText(/pace/i)).toBeNull();
});

test("a fresh reading is not marked stale", () => {
  render(<CapacityBar account={acct()} now={NOW} />);
  expect(screen.getByTestId("capacity-bar")).toHaveAttribute("data-stale", "false");
  expect(screen.queryByText(/updated/)).toBeNull();
});

test("no reading says so, with no NaN", () => {
  const { container } = render(<CapacityBar account={acct({ usage_age_s: null, windows: [] })} now={NOW} />);
  expect(screen.getByText("No usage yet")).toBeInTheDocument();
  expect(screen.queryByRole("meter")).toBeNull();
  expect(container.textContent).not.toMatch(/NaN|Invalid/);
});

test("an unknown percent shows a question, not a number", () => {
  const { container } = render(
    <CapacityBar account={acct({ windows: [{ kind: "session", used_percent: null, resets_at: null, age_s: 0 }] })} now={NOW} />,
  );
  expect(screen.getByText("Usage unknown")).toBeInTheDocument();
  expect(container.textContent).not.toMatch(/NaN|Invalid|null/);
});

test("an account that is not ready shows its state; ready does not", () => {
  render(<CapacityBar account={acct({ state: "needs login" })} now={NOW} />);
  expect(screen.getByText("needs login")).toBeInTheDocument();
  cleanup();
  render(<CapacityBar account={acct({ state: "ready" })} now={NOW} />);
  expect(screen.queryByText("ready")).toBeNull();
});

test("no cost and no prices on the card", () => {
  const { container } = render(<CapacityBar account={acct()} now={NOW} />);
  expect(container.textContent).not.toMatch(/[$€£]|cost|price/i);
});

test("the strip is one line per account, lowest share left first", () => {
  render(
    <CapacityStrip
      rows={[
        acct({ alias: "a", windows: [{ kind: "session", used_percent: 10, resets_at: iso(2 * H), age_s: 0 }] }),
        acct({ alias: "b", windows: [{ kind: "session", used_percent: 90, resets_at: iso(2 * H), age_s: 0 }] }),
      ]}
    />,
  );
  const items = within(screen.getByRole("list", { name: "Account capacity" })).getAllByRole("listitem");
  expect(items.map((i) => i.textContent)).toEqual([expect.stringContaining("b"), expect.stringContaining("a")]);
  expect(items[0]).toHaveTextContent("10% left");
});

// P2e final fix: the strip read "58% left" for a cooling account.
test("a cooling or broken account says so in a word, in local time, and comes first", () => {
  expect(stateWord("cooling (session) until Oct 20 14:00Z")).toBe("cooling");
  expect(stateWord("needs login")).toBe("needs login");
  expect(stateWord("ready")).toBeNull();
  expect(stateWord("not checked")).toBeNull();
  const cooling = acct({
    alias: "cool",
    state: "cooling (session) until Oct 20 14:00Z",
    cooldown_until: iso(2 * H),
    windows: [{ kind: "session", used_percent: 42, resets_at: iso(2 * H), age_s: 0 }],
  });
  render(
    <CapacityStrip
      now={NOW}
      rows={[
        acct({ alias: "tight", windows: [{ kind: "session", used_percent: 95, resets_at: iso(2 * H), age_s: 0 }] }),
        cooling,
        acct({ alias: "login", state: "needs login", windows: [{ kind: "session", used_percent: 0, resets_at: iso(2 * H), age_s: 0 }] }),
      ]}
    />,
  );
  const items = within(screen.getByRole("list", { name: "Account capacity" })).getAllByRole("listitem");
  // blocked accounts first (tightest among them first), then the ready ones
  expect(items.map((i) => i.querySelector("strong")?.textContent)).toEqual(["cool", "login", "tight"]);
  // Tokyo is UTC+9: 14:00Z reads 23:00, never the server's UTC text
  expect(items[0]).toHaveTextContent(/cooling until (23:00|11:00 PM) · 58% left/);
  expect(items[0]).not.toHaveTextContent(/Z|session/);
  expect(items[0]).toHaveAttribute("data-level", "low");
  expect(items[1]).toHaveTextContent("needs login · 100% left");
  expect(items[2]).toHaveTextContent("5% left");
  expect(items[2]).not.toHaveTextContent(/cooling|login/);
  cleanup();
  render(<CapacityBar account={cooling} now={NOW} />);
  expect(screen.getByText(/^cooling until (23:00|11:00 PM)$/)).toBeInTheDocument();
});

test("the strip renders nothing without accounts", () => {
  const { container } = render(<CapacityStrip rows={[]} />);
  expect(container).toBeEmptyDOMElement();
});

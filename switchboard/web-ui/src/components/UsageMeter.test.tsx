/*
 * UsageMeter shows how much of an account's limit is used.
 *
 * Failure modes, written before the component:
 * 1. a meter with no reset time prints "resets Invalid Date";
 * 2. a meter over 100% overflows its track;
 * 3. the meter has no role or value, so a screen reader cannot read it;
 * 4. a negative or fractional percent breaks the bar or the text.
 */
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { UsageMeter } from "./UsageMeter";

afterEach(cleanup);

// A Monday at midday UTC: Monday in every time zone from -11 to +11.
const MONDAY = "2026-10-12T12:00:00Z";

test("72% with a Monday reset", () => {
  render(<UsageMeter percent={72} resetsAt={MONDAY} label="weekly limit" />);
  const meter = screen.getByRole("meter");
  expect(meter).toHaveAttribute("aria-valuenow", "72");
  expect(screen.getByText("72% of weekly limit used · resets Mon")).toBeInTheDocument();
  expect(meter.firstElementChild).toHaveStyle({ width: "72%" });
});

test("no reset time says nothing about a reset", () => {
  const { container } = render(<UsageMeter percent={72} resetsAt={null} label="weekly limit" />);
  expect(screen.getByText("72% of weekly limit used")).toBeInTheDocument();
  expect(container.textContent).not.toMatch(/resets|Invalid/);
});

test("an unreadable reset time is left out", () => {
  const { container } = render(<UsageMeter percent={10} resetsAt="soon" label="weekly limit" />);
  expect(container.textContent).not.toMatch(/resets|Invalid/);
});

test("over 100% fills the track and no more, and still says the number", () => {
  render(<UsageMeter percent={130} label="weekly limit" />);
  expect(screen.getByRole("meter").firstElementChild).toHaveStyle({ width: "100%" });
  expect(screen.getByRole("meter")).toHaveAttribute("aria-valuenow", "100");
  expect(screen.getByText("130% of weekly limit used")).toBeInTheDocument();
});

test("a fraction is rounded and a negative is an empty bar", () => {
  render(<UsageMeter percent={41.6} label="session limit" />);
  expect(screen.getByText("42% of session limit used")).toBeInTheDocument();
  cleanup();
  render(<UsageMeter percent={-5} label="session limit" />);
  expect(screen.getByRole("meter").firstElementChild).toHaveStyle({ width: "0%" });
});

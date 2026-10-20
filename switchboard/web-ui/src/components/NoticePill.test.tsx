/*
 * config changes: a settings change's notice carries the whole diff. Ways it
 * can fail, written first:
 * 1. the diff's lines run together (whitespace collapsed), so it cannot be read;
 * 2. a line is cut (a capped box or an ellipsis);
 * 3. its text rendered as HTML;
 * 4. a one-line notice changes look.
 * CLI Chat Task 5: the thread's notice is now NoticeLine (a dim line, not a
 * pill); the same four apply to it.
 */
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { NoticeLine } from "./NoticePill"; // CLI Chat Task 5

afterEach(cleanup);

const DIFF = [
  "Settings changed as you asked (switchboard.yaml), by the orchestrator.",
  "⚠ This changes a security setting: max_concurrent_runs.",
  "Reason: <img src=x onerror=alert(1)>",
  "--- switchboard.yaml",
  "+++ switchboard.yaml (new)",
  ...Array.from({ length: 80 }, (_, n) => `+  - tool-${n}`),
  "Backup of the old file: /etc/switchboard/switchboard.yaml.bak-20261005T090000Z-change-cc_1",
].join("\n");

// CLI Chat Task 5
test("a multi-line notice line keeps every line, as text", () => {
  render(<NoticeLine text={DIFF} at="2026-10-20T10:00:00+00:00" />);
  const note = screen.getByRole("note");
  expect(note.className).toContain("multiline");
  expect(note.querySelector("img")).toBeNull();
  const text = note.querySelector(".notice-text")?.textContent ?? "";
  expect(text).toBe(DIFF); // every line, newlines kept (pre-wrap shows them)
});

test("a one-line notice line", () => {
  render(<NoticeLine text="Plan ready" at={new Date(Date.now() - 2 * 60_000).toISOString()} />);
  const note = screen.getByRole("note");
  expect(note.className).toBe("notice-line");
  expect(note.tagName).toBe("P");
  expect(note).toHaveTextContent(/Plan ready · 2 ?m(in)? ago/);
});
// end CLI Chat Task 5

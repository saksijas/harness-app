/*
 * config changes: a settings change's notice carries the whole diff. Ways it
 * can fail, written first:
 * 1. the diff's lines run together (whitespace collapsed), so it cannot be read;
 * 2. a line is cut (a capped box or an ellipsis);
 * 3. its text rendered as HTML;
 * 4. a one-line notice changes look.
 */
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { NoticePill } from "./NoticePill";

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

test("a multi-line notice keeps every line, as text", () => {
  render(<NoticePill text={DIFF} at="2026-10-20T10:00:00+00:00" />);
  const note = screen.getByRole("note");
  expect(note.className).toContain("multiline");
  expect(note.querySelector("img")).toBeNull();
  const text = note.querySelector(".notice-text")?.textContent ?? "";
  expect(text).toBe(DIFF); // every line, newlines kept (pre-wrap shows them)
});

test("a one-line notice stays a pill", () => {
  render(<NoticePill text="Plan ready" at="2026-10-20T10:00:00+00:00" />);
  expect(screen.getByRole("note").className).toBe("notice-pill");
});

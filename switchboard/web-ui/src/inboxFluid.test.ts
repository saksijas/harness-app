import { readFileSync } from "node:fs";
import { expect, test } from "vitest";

// Layout check (jsdom has no layout): the Inbox rules cap nothing and wrap 3 -> 2 -> 1.
const css = readFileSync(`${process.cwd()}/src/styles.css`, "utf8");

test("the Inbox grid is fluid: no cap, 1/2/3 columns, Agents widest", () => {
  const block = css.slice(css.indexOf(".panes.overview {"), css.indexOf("/* end Inbox polish */"));
  expect(block).not.toMatch(/\.panes\.overview\s*{[^}]*max-width/);
  expect(block).toContain("minmax(260px, 1fr) minmax(360px, 2fr) minmax(260px, 1fr)");
  expect(block).toMatch(/repeat\(2, minmax\(0, 1fr\)\)/);
  expect(block).toMatch(/main:has\(> \.panes\.overview\)\s*{\s*max-width: none/);
});

// @vitest-environment node
/*
 * M5 Task 11 failure modes (the stylesheet half; jsdom has no layout, so the
 * real width check at 360 px is Task 16's browser flow):
 * 1. A long reason, node name or id widens the phone page: the chip, the
 *    graph panel and the settings section must wrap anywhere.
 * 2. The graph nodes are a row (horizontal scroll on a phone) instead of one
 *    vertical stack.
 * 3. Something in the M5 block forbids wrapping (`white-space: nowrap`).
 * 4. An M5 edit to the stylesheet is not fenced (`/* M5 Task 11 ... end M5
 *    Task 11 *\/`), so the merge is not mechanical.
 */
import { readFileSync } from "node:fs";
import { expect, test } from "vitest";

const css = readFileSync(new URL("./styles.css", import.meta.url), "utf8");
const START = "/* M5 Task 11:";
const END = "/* end M5 Task 11 */";
const block = css.slice(css.indexOf(START), css.indexOf(END));

function rule(selector: string): string {
  const at = block.indexOf(`${selector} {`);
  expect(at, `${selector} has a rule in the M5 Task 11 block`).toBeGreaterThanOrEqual(0);
  return block.slice(at, block.indexOf("}", at));
}

test("the M5 Task 11 block is fenced", () => {
  expect(css.indexOf(START)).toBeGreaterThanOrEqual(0);
  expect(css.indexOf(END)).toBeGreaterThan(css.indexOf(START));
});

test("the chip, the panel, the ids and the settings section wrap anywhere", () => {
  for (const selector of [".executor-diverged", ".graph-panel", ".graph-panel .wrap", ".executor-settings"]) {
    expect(rule(selector), selector).toMatch(/overflow-wrap:\s*anywhere/);
  }
  expect(block).toMatch(/\.executor-chip,[^{]*\{[^}]*overflow-wrap:\s*anywhere/);
});

test("the graph nodes are one vertical stack", () => {
  const nodes = rule(".graph-nodes.stacked");
  expect(nodes).toMatch(/display:\s*flex/);
  expect(nodes).toMatch(/flex-direction:\s*column/);
});

test("nothing in the block forbids wrapping or scrolls sideways", () => {
  expect(block).not.toMatch(/white-space:\s*nowrap/);
  expect(block).not.toMatch(/overflow-x:\s*(auto|scroll)/);
});

// M5 final fix C: failure mode, written first: the Python fallback chip reads the
// same as a plain Python chip (no amber), or its rule sits outside a fence so
// the merge is not mechanical.
test("the fallback chip is amber and its rule is fenced", () => {
  const start = css.indexOf("/* M5 final fix C:");
  const end = css.indexOf("/* end M5 final fix C */");
  expect(start).toBeGreaterThanOrEqual(0);
  expect(end).toBeGreaterThan(start);
  const fenced = css.slice(start, end);
  expect(fenced).toMatch(/\.executor-fallback \{[^}]*color:\s*var\(--attention\)/);
  expect(fenced).not.toMatch(/white-space:\s*nowrap/);
});
// end M5 final fix C

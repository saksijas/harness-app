// @vitest-environment node
/*
 * Settings cards fit (the stylesheet half; jsdom has no layout, so the real
 * width checks are the m2b browser flow at 390 px). Failure modes:
 * 1. Every account cell has `overflow-wrap: anywhere`, which lets the table
 *    squeeze a column to one letter: "Check now" breaks into "Chec / k now",
 *    an alias into "claude- / b", a fix command letter by letter.
 * 2. The button and the alias have no `white-space: nowrap`.
 * 3. The fix command (a long `--config <dir>` path, no spaces) widens the
 *    card instead of wrapping: the code needs `overflow-wrap: anywhere`, and
 *    only the code (words elsewhere never break mid-word).
 * 4. The table is wider than its card and widens the page (390 px phone):
 *    it must scroll inside its own container.
 * 5. On desktop the Accounts card is the narrow column (3fr / 2fr).
 * 6. The edit is not fenced, so a merge is not mechanical.
 */
import { readFileSync } from "node:fs";
import { expect, test } from "vitest";

const css = readFileSync(new URL("./styles.css", import.meta.url), "utf8");
const START = "/* Fix: Settings cards fit";
const END = "/* end Fix: Settings cards fit */";
const block = css.slice(css.indexOf(START), css.indexOf(END));

function rule(source: string, selector: string): string {
  const at = source.indexOf(`${selector} {`);
  expect(at, `${selector} has a rule`).toBeGreaterThanOrEqual(0);
  return source.slice(at, source.indexOf("}", at));
}

test("the block is fenced", () => {
  expect(css.indexOf(START)).toBeGreaterThanOrEqual(0);
  expect(css.indexOf(END)).toBeGreaterThan(css.indexOf(START));
});

test("no account cell wraps anywhere; only the fix command does", () => {
  // Anywhere in the stylesheet, `table.accounts td` never gets `anywhere`.
  for (const m of css.matchAll(/([^{}]*)\{([^}]*)\}/g)) {
    const selectors = m[1]!.split(",").map((s) => s.trim());
    if (selectors.includes("table.accounts td")) {
      expect(m[2], "table.accounts td").not.toMatch(/overflow-wrap:\s*anywhere/);
    }
  }
  expect(rule(block, "table.accounts td")).toMatch(/overflow-wrap:\s*break-word/);
  expect(rule(block, "table.accounts .fix-command")).toMatch(/overflow-wrap:\s*anywhere/);
});

test("buttons and aliases in the accounts table never break mid-word", () => {
  expect(rule(block, "table.accounts .nowrap")).toMatch(/white-space:\s*nowrap/);
});

test("the table scrolls inside its own card", () => {
  const scroll = rule(block, ".table-scroll");
  expect(scroll).toMatch(/overflow-x:\s*auto/);
  expect(scroll).toMatch(/max-width:\s*100%/);
  // A grid item grows to its content's min-content unless told otherwise:
  // the card would stretch past the phone instead of the table scrolling.
  expect(rule(block, ".panes.settings > section")).toMatch(/min-width:\s*0/);
});

test("on desktop the Accounts column is at least as wide as the left one", () => {
  const grid = rule(block, ".panes.settings");
  const fr = [...grid.matchAll(/minmax\(0,\s*(\d+(?:\.\d+)?)fr\)/g)].map((m) => Number(m[1]));
  expect(fr).toHaveLength(2);
  expect(fr[1]!).toBeGreaterThanOrEqual(fr[0]!);
});

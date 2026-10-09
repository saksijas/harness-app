// @vitest-environment node
/*
 * repolish final fix (B-I3): the toast's Undo is the only undo on phones.
 * jsdom has no layout, so this pins the stylesheet half. Failure modes:
 * 1. sonner's own rule (`[data-sonner-toast][data-styled='true'] [data-button]`,
 *    height 24px, 12px text) wins because ours is less specific;
 * 2. ours sets a min-height but leaves sonner's fixed height in force;
 * 3. the size is a literal instead of the --tap token;
 * 4. the edit is not fenced.
 */
import { readFileSync } from "node:fs";
import { expect, test } from "vitest";

const css = readFileSync(new URL("./styles.css", import.meta.url), "utf8");
const START = "/* repolish final fix: toast buttons";
const END = "/* end repolish final fix: toast buttons */";
const SONNER = "[data-sonner-toast][data-styled='true'] [data-button]";

const specificity = (selector: string) => (selector.match(/\[/g) ?? []).length;

test("the toast button rule is fenced, beats sonner's, and is at least --tap", () => {
  const at = css.indexOf(START);
  expect(at).toBeGreaterThanOrEqual(0);
  const block = css.slice(at, css.indexOf(END));
  expect(block.length).toBeGreaterThan(0);
  const m = /([^{}/]*\[data-button\][^{}]*)\{([^}]*)\}/.exec(block);
  expect(m, "a [data-button] rule").not.toBeNull();
  const selector = m![1]!.trim();
  const body = m![2]!;
  expect(specificity(selector)).toBeGreaterThan(specificity(SONNER));
  expect(body).toMatch(/min-height:\s*var\(--tap\)/);
  expect(body).toMatch(/min-width:\s*var\(--tap\)/);
  expect(body).toMatch(/height:\s*auto/);
  expect(body).toMatch(/font-size:\s*var\(--fs-sm\)/);
});

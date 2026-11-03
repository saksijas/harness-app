// @vitest-environment node
/*
 * 048 Task 8 (spec 2026-11-03-048-050 §4): the terminal look's stylesheet
 * half (jsdom has no layout; the Look spec checks the computed styles).
 * Failure modes:
 * 1. a surface the spec names (Chat, the Workspace transcript, Agents, a
 *    .term-surface) is left out of the terminal block;
 * 2. the font stack, sizes (13px desktop, 14px phone) or line-height drift;
 * 3. a marker (● ❯ ⎿) is missing, or applies outside data-look="terminal"
 *    (hybrid must stay look B);
 * 4. tables lose their cell borders, headings change size, code blocks keep
 *    a background;
 * 5. the prompt glyph shows in hybrid.
 */
import { readFileSync } from "node:fs";
import { expect, test } from "vitest";

const css = readFileSync("src/styles.css", "utf8");
const block = css.slice(css.indexOf("/* 048 Task 8: the terminal look (spec"), css.indexOf("/* end 048 Task 8 */"));

test("the block is fenced and names every surface", () => {
  expect(block.length).toBeGreaterThan(100);
  for (const surface of [".chat .messages", ".ws-transcript-wrap", ".agent-view", ".term-surface"])
    expect(block).toContain(surface);
});

test("the font, sizes and line height", () => {
  expect(block).toContain("--term-font: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace");
  expect(css).toMatch(/:root \{ --fs-term: 14px; \}\n@media \(min-width: 1024px\) \{ :root \{ --fs-term: 13px; \} \}\n\/\* end tokens \*\//);
  expect(block).toMatch(/font-size: var\(--fs-term\); line-height: 1\.5/);
});

test("every marker and rule is under data-look=terminal", () => {
  for (const glyph of ['content: "●"', 'content: "❯"', 'content: "⎿"']) expect(block).toContain(glyph);
  const rules = block.split("\n").filter((l) => l.includes("{") && !l.trim().startsWith(":root") && !l.includes("@media"));
  for (const rule of rules) {
    if (rule.startsWith(".term-prompt { display: none")) continue;
    expect(rule, rule).toMatch(/^\[data-look="terminal"\]/);
  }
});

test("Markdown: ruled cells, bold headings at text size, code with a left rule", () => {
  expect(block).toMatch(/:is\(th, td\) \{ border: 1px solid var\(--border\)/);
  expect(block).toMatch(/:is\(h1, h2, h3, h4, h5, h6\) \{ font-size: inherit; font-weight: 700/);
  expect(block).toMatch(/\.markdown pre \{ background: none;[^}]*border-left: 2px solid/);
});

test("the prompt glyph shows only in the terminal look", () => {
  expect(block).toContain(".term-prompt { display: none; }");
  expect(block).toContain('[data-look="terminal"] .term-prompt { display: inline-flex;');
});

// @vitest-environment node
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// P2e Task 1: after the token block, styles.css uses the type scale, the radius
// scale and the two breakpoints. Today's offenders are listed in ALLOWED with
// their counts; each later task deletes the entries it fixes. A new offender,
// or a fixed one still listed, fails the test.
const css = readFileSync(new URL("./styles.css", import.meta.url), "utf8");
const rest = css.slice(css.indexOf("/* end tokens */")).replace(/\/\*[\s\S]*?\*\//g, "");

const FONT_OK = /^(var\(--fs-(xs|sm|md|lg|xl)\)|inherit|1em|max\(16px, 1em\))$/;
const RADIUS_PART_OK = /^(var\(--r-(sm|md|pill)\)|0|50%|inherit)$/;
const MEDIA_OK = /^\((min|max)-width: (640|1024)px\)$/;
const FEATURE_OK = /^\((prefers-[a-z-]+: [a-z-]+|pointer: (coarse|fine)|hover: (none|hover))\)$/;

/** "kind|value" of every offending declaration or query in the file. */
export function offenders(source: string): string[] {
  const found: string[] = [];
  for (const m of source.matchAll(/(?:^|[;{\s])font-size:\s*([^;}]+)/g)) {
    const v = (m[1] as string).trim();
    if (!FONT_OK.test(v)) found.push(`font-size|${v}`);
  }
  for (const m of source.matchAll(/(?:^|[;{\s])border(?:-[a-z]+)*-radius:\s*([^;}]+)/g)) {
    const v = (m[1] as string).trim();
    if (!v.split(/\s+/).every((p) => RADIUS_PART_OK.test(p))) found.push(`radius|${v}`);
  }
  for (const m of source.matchAll(/@media\s+([^{]+)\{/g)) {
    const q = (m[1] as string).trim();
    for (const part of q.split(/\s+and\s+/)) {
      const p = part.trim();
      if (!MEDIA_OK.test(p) && !FEATURE_OK.test(p)) found.push(`media|${q}`);
    }
  }
  return found;
}

function tally(list: string[]): Record<string, number> {
  const out: Record<string, number> = {};
  for (const k of list) out[k] = (out[k] ?? 0) + 1;
  return Object.fromEntries(Object.entries(out).sort(([a], [b]) => a.localeCompare(b)));
}

// Today's offenders. Shrinks as tasks move pages onto the scales.
const ALLOWED: Record<string, number> = {
  "font-size|0.8125rem": 5,
  "font-size|0.85rem": 10,
  "font-size|0.8rem": 3,
  "font-size|0.95rem": 3,
  "font-size|0.9em": 1,
  "font-size|0.9rem": 1,
  "font-size|1.1rem": 1,
  "font-size|11px": 2,
  "font-size|13px": 5,
  "font-size|15px": 1,
  "media|(max-width: 1023px)": 1,
  "media|(max-width: 600px)": 1,
  "media|(min-width: 700px)": 2,
  "media|(min-width: 900px)": 2,
  "radius|10px": 2,
  "radius|12px": 2,
  "radius|16px": 3,
  "radius|16px 16px 4px 16px": 1,
  "radius|28px": 1,
  "radius|4px": 4,
  "radius|6px": 1,
};

describe("styles.css uses the scales", () => {
  it("the checker catches a raw size, a raw radius and a stray breakpoint", () => {
    expect(
      offenders(".a{font-size:13px}.b{border-radius:6px}@media (min-width: 700px){.c{}}"),
    ).toEqual(["font-size|13px", "radius|6px", "media|(min-width: 700px)"]);
    expect(
      offenders(
        ".a{font-size:var(--fs-sm)}.b{border-radius:var(--r-pill) var(--r-pill) 0 0}@media (min-width: 1024px) and (pointer: fine){.c{}}",
      ),
    ).toEqual([]);
  });
  it("has no offender outside the allowlist, and the allowlist has no stale entry", () => {
    expect(tally(offenders(rest))).toEqual(ALLOWED);
  });
});

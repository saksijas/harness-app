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
// max queries stop a hair under the min breakpoint, so no width matches both
const MEDIA_OK = /^\((min-width: (640|1024)px|max-width: (639\.98|1023\.98)px)\)$/;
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

// P2e Task 10: every page is on the scales, so the allowlist is empty and stays so.
const ALLOWED: Record<string, number> = {};

describe("styles.css uses the scales", () => {
  it("the checker catches a raw size, a raw radius and a stray breakpoint", () => {
    expect(
      offenders(".a{font-size:13px}.b{border-radius:6px}@media (min-width: 700px){.c{}}@media (max-width: 1024px){.d{}}"),
    ).toEqual(["font-size|13px", "radius|6px", "media|(min-width: 700px)", "media|(max-width: 1024px)"]);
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

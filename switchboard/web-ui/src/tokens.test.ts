// @vitest-environment node
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// P2e Task 1: after the token block, styles.css uses the type scale, the radius
// scale and the two breakpoints. Today's offenders are listed in ALLOWED with
// their counts; each later task deletes the entries it fixes. A new offender,
// or a fixed one still listed, fails the test.
const css = readFileSync(new URL("./styles.css", import.meta.url), "utf8");
const rest = css.slice(css.indexOf("/* end tokens */")).replace(/\/\*[\s\S]*?\*\//g, "");

const FONT_OK = /^(var\(--fs-(xs|sm|md|lg|xl|chat|mono|term)\)|inherit|1em|max\(16px, 1em\))$/; // CLI Chat Task 1: chat, mono; 048 Task 8: term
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

// CLI Chat Task 1: the shared size tokens of the CLI-style Chat
// (docs/superpowers/plans/2026-10-20-cli-chat-delivery-1.md). Ways it can go
// wrong: a token missing or with another value; a copy in a light block (the
// themes would drift); a second definition; the 1024px --gutter override
// outside the fence or at another breakpoint; --panel-w gone, which leaves
// --drawer-w unset. Delivery 2 (docs/superpowers/plans/2026-10-20-cli-chat-
// delivery-2.md) adds --measure, --fs-chat and --fs-mono and deletes the old
// page cap token: a page cap that survives through it; the coarse-pointer
// --fs-chat override missing, outside the fence or with another value.
describe("CLI Chat size tokens", () => {
  const fence = css.slice(0, css.indexOf("/* end tokens */"));
  const first = fence.slice(fence.indexOf(":root {"), fence.indexOf("@media (prefers-color-scheme: light)"));
  const light = fence.slice(
    fence.indexOf("@media (prefers-color-scheme: light)"),
    fence.indexOf("@media (prefers-reduced-motion: reduce)"),
  );
  const TOKENS: Record<string, string> = {
    "--gutter": "var(--s4)",
    "--line-gap": "var(--s1)",
    "--turn-gap": "var(--s3)",
    "--glyph-col": "2ch",
    "--footer-h": "var(--tap)",
    "--drawer-w": "var(--panel-w)",
    "--measure": "120ch",
    "--fs-chat": "15px",
    "--fs-mono": "13px",
  };
  const decl = (name: string) => new RegExp(`${name}:\\s*([^;]+);`, "g");

  it("defines each token once, in the first :root block, inside the CLI Chat fence", () => {
    const block = first.slice(first.indexOf("/* CLI Chat Task 1 */"), first.indexOf("/* end CLI Chat Task 1 */"));
    expect(first.indexOf("/* CLI Chat Task 1 */")).toBeGreaterThan(first.indexOf("--tap:"));
    for (const [name, value] of Object.entries(TOKENS)) {
      expect([...block.matchAll(decl(name))].map((m) => m[1]), name).toEqual([value]);
      expect(light.match(decl(name)), `${name} in a light block`).toBeNull();
      expect(rest.match(decl(name)), `${name} after the token fence`).toBeNull();
    }
    expect(first).toMatch(/--panel-w:\s*20rem;/);
  });

  it("widens --gutter to --s5 from 1024px, inside the fence", () => {
    const overrides = [...fence.matchAll(/@media \(min-width: 1024px\) \{ :root \{ --gutter: ([^;]+); \} \}/g)];
    expect(overrides.map((m) => m[1])).toEqual(["var(--s5)"]);
    expect([...fence.matchAll(decl("--gutter"))].map((m) => m[1])).toEqual(["var(--s4)", "var(--s5)"]);
  });

  it("has no page cap token; --fs-chat is the body size on coarse pointers, inside the fence", () => {
    expect(css).not.toContain(["--page", "max"].join("-")); // spelled apart, so a grep for the old name finds nothing
    const overrides = [...fence.matchAll(/@media \(pointer: coarse\) \{ :root \{ --fs-chat: ([^;]+); \} \}/g)];
    expect(overrides.map((m) => m[1])).toEqual(["var(--fs-md)"]);
    expect([...css.matchAll(decl("--fs-chat"))].map((m) => m[1])).toEqual(["15px", "var(--fs-md)"]);
  });
});

// CLI Chat Task 3: the footer is the last thing on Chat's screen, so it pads
// the bottom safe-area inset and the composer no longer does. Chromium cannot
// fake env(safe-area-inset-bottom), so this reads the CSS.
describe("CLI Chat safe area", () => {
  const plain = css.replace(/\/\*[\s\S]*?\*\//g, "");
  it("the footer pads the bottom inset; the composer no longer does", () => {
    expect(plain).toMatch(/\.chat-footer\s*\{[^}]*padding-bottom:\s*max\(var\(--s2\), var\(--safe-b\)\)/);
    const composer = [...plain.matchAll(/([^{}]*\.composer[^{}]*)\{([^}]*)\}/g)];
    expect(composer.length).toBeGreaterThan(0);
    expect(composer.filter((m) => m[2]!.includes("safe-area-inset-bottom")).map((m) => m[1]!.trim())).toEqual([]);
  });
});

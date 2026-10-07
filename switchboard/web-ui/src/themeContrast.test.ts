// @vitest-environment node
/*
 * The warm theme's contract (mint, lavender, coral, honey, cream) (the stylesheet half; jsdom has no
 * cascade). Failure modes written down first:
 * 1. the token fence is missing, or the light and dark blocks define
 *    different tokens (a token that exists in one mode only);
 * 2. any text pair falls below WCAG AA 4.5:1 in light or in dark mode: body,
 *    muted, link, status colours on every surface they sit on (page, panel,
 *    both chat surfaces, notice, alert);
 * 3. the primary button or the count pill is unreadable (white on the light
 *    dark-mode accent was 2.49:1): `--on-accent` on `--accent` and `--danger`;
 * 4. control borders or the focus ring fall below 3:1 (WCAG 1.4.11);
 * 5. a colour literal sits outside the fence, so a later change bypasses
 *    this table;
 * 6. the light page is stark white or near-black, i.e. not soft;
 * 7. your bubble (solid mint) loses its label contrast, or the orchestrator
 *    gets a bubble again (replies are plain text beside a lavender avatar);
 * 8. `color-scheme: light dark` is gone (dark mode must follow the device);
 * 9. primary buttons and the count pill still use a literal `#fff`;
 * 10. the round send button's arrow (an icon) or the Allow button label falls
 *    below its contrast: the icon needs 3:1, the label 4.5:1.
 */
import { readFileSync } from "node:fs";
import { expect, test } from "vitest";

const css = readFileSync(new URL("./styles.css", import.meta.url), "utf8");
const START = "/* Theme: warm palette";
const END = "/* end Theme: warm palette */";
const fence = css.slice(css.indexOf(START), css.indexOf(END));

function tokens(block: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const m of block.matchAll(/(--[a-z0-9-]+):\s*([^;]+);/g)) out[m[1]!] = m[2]!.trim();
  return out;
}

const darkAt = fence.indexOf("@media (prefers-color-scheme: dark)");
const lightBlock = fence.slice(fence.indexOf(":root"), darkAt);
const darkBlock = fence.slice(darkAt);
const light = tokens(lightBlock);
const dark = tokens(darkBlock);

function hex(value: string, scheme: Record<string, string>): string {
  const ref = /^var\((--[a-z0-9-]+)\)$/.exec(value);
  const v = ref ? scheme[ref[1]!]! : value;
  expect(v, `${value} resolves to a hex colour`).toMatch(/^#[0-9a-f]{6}$/i);
  return v;
}

function luminance(color: string): number {
  const n = Number.parseInt(color.slice(1), 16);
  const [r, g, b] = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map((c) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  }) as [number, number, number];
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

export function ratio(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number];
  return (hi + 0.05) / (lo + 0.05);
}

const REQUIRED = [
  "--bg",
  "--panel",
  "--text",
  "--muted",
  "--border",
  "--control-border",
  "--accent",
  "--on-accent",
  "--accent-soft",
  "--ok",
  "--ok-soft",
  "--warn",
  "--danger",
  "--focus",
  "--notice-bg",
  "--alert-bg",
  "--mine",
  "--on-mine",
  "--lav",
  "--lav-soft",
  "--honey",
  "--send",
  "--on-send",
];

const SURFACES = [
  "--bg",
  "--panel",
  "--accent-soft",
  "--ok-soft",
  "--notice-bg",
  "--alert-bg",
  "--lav-soft",
];
// The status colours are only ever drawn on the surfaces they sit on.
const TEXT_PAIRS: [string, string[]][] = [
  ["--text", SURFACES],
  ["--muted", SURFACES],
  ["--accent", SURFACES],
  ["--ok", SURFACES],
  ["--warn", SURFACES],
  ["--danger", SURFACES],
  ["--lav", ["--bg", "--panel", "--lav-soft"]],
];

test("the token fence exists and both modes define the same tokens", () => {
  expect(css.indexOf(START)).toBeGreaterThanOrEqual(0);
  expect(css.indexOf(END)).toBeGreaterThan(css.indexOf(START));
  for (const name of REQUIRED) {
    expect(light[name], `light ${name}`).toBeDefined();
    expect(dark[name], `dark ${name}`).toBeDefined();
  }
  const colourOnly = (t: Record<string, string>) =>
    Object.keys(t).filter((k) => /^#|^var\(/.test(t[k]!)).sort();
  expect(colourOnly(dark)).toEqual(colourOnly(light));
});

for (const [mode, scheme] of [
  ["light", light],
  ["dark", dark],
] as const) {
  test(`${mode}: every text pair passes WCAG AA (4.5:1)`, () => {
    const failures: string[] = [];
    for (const [fg, backgrounds] of TEXT_PAIRS) {
      for (const bg of backgrounds) {
        const r = ratio(hex(scheme[fg]!, scheme), hex(scheme[bg]!, scheme));
        if (r < 4.5) failures.push(`${fg} on ${bg} = ${r.toFixed(2)}`);
      }
    }
    expect(failures).toEqual([]);
  });

  test(`${mode}: primary button and count pill labels pass (on-accent on accent and danger)`, () => {
    const onAccent = hex(scheme["--on-accent"]!, scheme);
    expect(ratio(onAccent, hex(scheme["--accent"]!, scheme))).toBeGreaterThanOrEqual(4.5);
    expect(ratio(onAccent, hex(scheme["--danger"]!, scheme))).toBeGreaterThanOrEqual(4.5);
  });

  test(`${mode}: the mint bubble and Allow label pass 4.5:1; the send arrow passes 3:1`, () => {
    const c = (name: string) => hex(scheme[name]!, scheme);
    expect(ratio(c("--on-mine"), c("--mine"))).toBeGreaterThanOrEqual(4.5);
    expect(ratio(c("--on-send"), c("--send"))).toBeGreaterThanOrEqual(3);
    // The composer pill and the round jump button sit on --bg / --panel.
    expect(ratio(c("--accent"), c("--panel"))).toBeGreaterThanOrEqual(3);
    // The disabled send button (muted arrow on the border colour) is still an icon.
    expect(ratio(c("--muted"), c("--border"))).toBeGreaterThanOrEqual(3);
    // Honey is only a border and tile colour; the tile's icon is --warn on --notice-bg.
    expect(ratio(c("--warn"), c("--notice-bg"))).toBeGreaterThanOrEqual(4.5);
  });

  test(`${mode}: control borders and the focus ring pass 3:1 on every surface`, () => {
    for (const bg of ["--bg", "--panel"]) {
      expect(
        ratio(hex(scheme["--control-border"]!, scheme), hex(scheme[bg]!, scheme)),
        `--control-border on ${bg}`,
      ).toBeGreaterThanOrEqual(3);
    }
    for (const bg of SURFACES) {
      expect(
        ratio(hex(scheme["--focus"]!, scheme), hex(scheme[bg]!, scheme)),
        `--focus on ${bg}`,
      ).toBeGreaterThanOrEqual(3);
    }
  });
}

test("the light page is soft: neither stark white nor dark", () => {
  const bg = hex(light["--bg"]!, light);
  expect(bg.toLowerCase()).not.toBe("#ffffff");
  expect(hex(light["--panel"]!, light).toLowerCase()).not.toBe("#ffffff");
  expect(luminance(bg)).toBeGreaterThan(0.75);
  expect(luminance(bg)).toBeLessThan(0.95);
  // The dark page is warm charcoal, not black.
  expect(luminance(hex(dark["--bg"]!, dark))).toBeGreaterThan(0.01);
});

test("no colour literal outside the fence; dark mode follows the device", () => {
  const outside = css.slice(0, css.indexOf(START)) + css.slice(css.indexOf(END));
  expect(outside.match(/#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/g)).toBeNull();
  expect(css).toContain("color-scheme: light dark");
});

test("your messages are solid mint; the orchestrator's replies have no bubble", () => {
  const mine = /\.messages li\.mine[^{]*\{[^}]*background:\s*(var\(--[a-z-]+\))/.exec(css);
  expect(mine?.[1]).toBe("var(--mine)");
  const theirs = /\.messages li\.theirs[^{]*\{[^}]*\}/.exec(css);
  expect(theirs?.[0]).not.toMatch(/background/);
  expect(css).toMatch(/\.avatar\s*\{[^}]*background:\s*var\(--lav-soft\)/);
});

test("the send button is a round coral token fill", () => {
  expect(css).toMatch(/\.composer button\.send\s*\{[^}]*border-radius:\s*50%[^}]*background:\s*var\(--send\)/);
});

test("primary buttons and the count pill use --on-accent, never a literal white", () => {
  const rule = (sel: string) => {
    const at = css.indexOf(`\n${sel} {`);
    expect(at, `${sel} has a rule`).toBeGreaterThanOrEqual(0);
    return css.slice(at, css.indexOf("}", at));
  };
  expect(rule("button.primary")).toContain("color: var(--on-accent)");
  expect(rule(".count")).toContain("color: var(--on-accent)");
});

test("approval buttons are 48px tall", () => {
  expect(css).toMatch(/\.approval-item \.actions button[^{]*\{[^}]*min-height:\s*48px/);
});

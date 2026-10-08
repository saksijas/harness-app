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
 * 11. chat polish: the operator's dark hexes drift (nav, pill, badge, path
 *    chip), a polish text pair (timestamp, parent path, subtitle, pill, badge,
 *    active tab) falls below 4.5:1, or coral comes back to the nav or the
 *    Questions badge (coral is only the send button and errors).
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
  "--honey-bg",
  "--honey-text",
  "--pill-bg",
  "--card-edge",
  "--nav-active-bg",
  "--nav-active-text",
  "--nav-underline",
  "--chip-bg",
  "--chip-border",
  "--chip-name",
  "--faint",
  "--sub",
  "--send-idle",
  "--send-idle-icon",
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
  // chat polish: timestamps and the parent path (--faint), subtitles (--sub)
  ["--faint", ["--bg", "--panel", "--chip-bg", "--card", "--raised"]],
  ["--sub", ["--bg", "--panel", "--chip-bg", "--card", "--raised"]],
  ["--text", ["--card", "--raised", "--log-bg", "--err-chip-bg"]],
  ["--muted", ["--card", "--raised", "--log-bg"]],
  ["--code-text", ["--code-bg"]],
  ["--err-chip-text", ["--err-chip-bg"]],
  ["--chip-name", ["--chip-bg"]],
  ["--honey-text", ["--honey-bg", "--pill-bg"]],
  ["--nav-active-text", ["--nav-active-bg"]],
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

  test(`${mode}: the underline and the idle send arrow pass 3:1 (non-text)`, () => {
    const c = (name: string) => hex(scheme[name]!, scheme);
    expect(ratio(c("--nav-underline"), c("--nav-active-bg"))).toBeGreaterThanOrEqual(3);
    expect(ratio(c("--send-idle-icon"), c("--send-idle"))).toBeGreaterThanOrEqual(3);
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
  // The dark page is near-black with a blue tint (#0a0a0f), not pure black.
  expect(luminance(hex(dark["--bg"]!, dark))).toBeGreaterThan(0.002);
});

test("no colour literal outside the fence; dark mode follows the device", () => {
  const outside = css.slice(0, css.indexOf(START)) + css.slice(css.indexOf(END));
  expect(outside.match(/#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(/g)).toBeNull();
  expect(css).toContain("color-scheme: light dark");
});

test("your messages are solid mint; the orchestrator's replies have no bubble", () => {
  const mine = /\.messages li\.mine \.msg-text\s*\{[^}]*background:\s*(var\(--[a-z-]+\))/.exec(css);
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
  // The Questions badge is honey, never coral (one meaning per colour).
  expect(rule(".count")).toContain("background: var(--honey-bg)");
  expect(rule(".count")).toContain("color: var(--honey-text)");
});

test("chat polish: the dark tokens are the operator's hexes (spec values that pass AA are kept)", () => {
  expect(dark["--honey-bg"]).toBe("#633806");
  expect(dark["--honey-text"]).toBe("#fac775");
  expect(dark["--pill-bg"]).toBe("#3a2a0e");
  expect(dark["--card-edge"]).toBe("#6b4a1a");
  expect(dark["--nav-active-bg"]).toBe("#2c2c2e");
  expect(dark["--nav-active-text"]).toBe("#f2f2f7");
  expect(dark["--nav-underline"]).toBe("#1d9e75");
  expect(dark["--chip-bg"]).toBe("#16161e");
  expect(dark["--chip-border"]).toBe("#34343f");
  expect(dark["--chip-name"]).toBe("#f2f2f7");
  expect(dark["--sub"]).toBe("#9a9aa8");
  expect(dark["--send-idle"]).toBe("#3a3a3c");
  expect(dark["--send"]).toBe("#d85a30");
  // spec #5e5e6b is 2.8:1 on the card; #888896 is the nearest grey that passes 4.5:1 on every surface
  expect(ratio("#5e5e6b", "#16161e")).toBeLessThan(4.5);
  expect(dark["--faint"]).toBe("#888896");
});

test("chat polish 2: the deep-space dark palette (spec hexes kept where they pass)", () => {
  const expected: Record<string, string> = {
    "--bg": "#0a0a0f",
    "--panel": "#0f0f15",
    "--card": "#16161e",
    "--raised": "#1e1e28",
    "--border": "#24242e",
    "--border-strong": "#34343f",
    "--input-border": "#24242e",
    "--text": "#f4f4f8",
    "--muted": "#9a9aa8",
    "--code-bg": "#1e1e28",
    "--code-text": "#cecbf6",
    "--log-bg": "#0a0a0f",
    "--err-edge": "#4a1b0c",
    "--err-chip-bg": "#4a1b0c",
    "--err-chip-text": "#f5c4b3",
  };
  for (const [k, v] of Object.entries(expected)) expect(dark[k], k).toBe(v);
  // spec #178a66 with white is 4.32:1; #178665 is the nearest deeper mint that passes
  expect(ratio("#ffffff", "#178a66")).toBeLessThan(4.5);
  expect(dark["--mine"]).toBe("#178665");
  // accents are kept
  expect(dark["--send"]).toBe("#d85a30");
  expect(dark["--nav-underline"]).toBe("#1d9e75");
  expect(dark["--honey"]).toBe("#ef9f27");
});

test("the nav: active tab is neutral with a mint underline; no coral in the nav", () => {
  const rule = (sel: string) => {
    const at = css.indexOf(`\n${sel} {`);
    expect(at, `${sel} has a rule`).toBeGreaterThanOrEqual(0);
    return css.slice(at, css.indexOf("}", at));
  };
  const active = rule(".top nav a.active");
  expect(active).toContain("background: var(--nav-active-bg)");
  expect(active).toContain("color: var(--nav-active-text)");
  expect(active).toContain("inset 0 -2px 0 var(--nav-underline)");
  for (const sel of [".top nav a", ".top nav a.active", ".count"]) {
    expect(rule(sel), sel).not.toMatch(/--accent|--send|--danger/);
  }
});

test("the send button: neutral idle, coral when ready; the pill and the card use their tokens", () => {
  expect(css).toMatch(/\.composer button\.send\[data-state="idle"\]\s*\{[^}]*background:\s*var\(--send-idle\)[^}]*color:\s*var\(--send-idle-icon\)/);
  const pill = /\.need-pill\s*\{[^}]*\}/.exec(css)?.[0] ?? "";
  for (const part of ["background: var(--pill-bg)", "color: var(--honey-text)", "font-size: 12px", "border-radius: 999px"]) {
    expect(pill).toContain(part);
  }
  expect(css).toMatch(/\.approval-item \.approval\s*\{[^}]*border:\s*1px solid var\(--card-edge\)[^}]*border-radius:\s*14px[^}]*padding:\s*14px 16px/);
  expect(css).toMatch(/\.messages\s*\{[^}]*max-width:\s*780px/);
  expect(css).toMatch(/\.composer\s*\{[^}]*max-width:\s*780px/);
  expect(css).toMatch(/\.msg-copy\s*\{[^}]*opacity:\s*0/);
  expect(css).toMatch(/@media \(hover: none\)\s*\{\s*\.msg-copy\s*\{[^}]*opacity:\s*1/);
});

test("approval buttons are 48px tall", () => {
  expect(css).toMatch(/\.approval-item \.actions button[^{]*\{[^}]*min-height:\s*48px/);
});

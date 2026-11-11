// @vitest-environment node
import { allCss } from "./styles/readCss"; // 083 C1
import { describe, expect, it } from "vitest";

// repolish Task 1 (dark) and P2e Task 1 (light): every text/surface pair the
// app draws, at WCAG AA, in both themes.
const css = allCss(); // 083 C1
const fence = css.slice(0, css.indexOf("/* end tokens */"));

/** The declarations of the first rule whose selector line starts with `open`. */
function block(open: string): string {
  const at = fence.indexOf(open);
  if (at < 0) throw new Error(`no rule starts with ${open}`);
  const from = fence.indexOf("{", at) + 1;
  return fence.slice(from, fence.indexOf("}", from));
}

const DARK = block(":root {");
const LIGHT_MEDIA = block(':root:not([data-theme="dark"]) {');
const LIGHT_ATTR = block(':root[data-theme="light"] {');

const normalise = (b: string) => b.replace(/\s+/g, " ").trim();

function lum(hex: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255) as [number, number, number];
  const lin = (c: number) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

export function ratio(a: string, b: string): number {
  const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p) as [number, number];
  return (x + 0.05) / (y + 0.05);
}

const rgb = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
const hex = (c: number[]) => "#" + c.map((v) => Math.round(v).toString(16).padStart(2, "0")).join("");
const mixOver = (fg: string, bg: string, p: number) =>
  hex(rgb(fg).map((v, i) => v * p + (rgb(bg)[i] as number) * (1 - p)));

const SURFACES = ["bg", "surface-1", "surface-2", "surface-3"];
const BODY = ["text", "text-2", "text-3"];
const ON_FILL: [string, string][] = [
  ["on-accent", "accent"],
  ["on-danger", "danger"],
];
const TONES = ["working", "attention", "success", "danger", "info"];
const STATUS_TEXT = [...TONES, "accent"];

function suite(name: string, decls: string, mixPercent: number) {
  const token = (n: string): string => {
    const m = decls.match(new RegExp(`--${n}:\\s*(#[0-9a-fA-F]{6})`));
    if (!m) throw new Error(`${name}: --${n} missing or not a #rrggbb literal`);
    return m[1] as string;
  };
  describe(`${name} tokens`, () => {
    for (const s of SURFACES)
      for (const t of BODY)
        it(`--${t} on --${s} >= 4.5`, () => expect(ratio(token(t), token(s))).toBeGreaterThanOrEqual(4.5));
    for (const [t, f] of ON_FILL)
      it(`--${t} on --${f} >= 4.5`, () => expect(ratio(token(t), token(f))).toBeGreaterThanOrEqual(4.5));
    for (const t of STATUS_TEXT)
      for (const s of ["surface-1", "surface-2"])
        it(`--${t} as text on --${s} >= 4.5`, () =>
          expect(ratio(token(t), token(s))).toBeGreaterThanOrEqual(4.5));
    it("--text on --accent-bubble >= 4.5", () =>
      expect(ratio(token("text"), token("accent-bubble"))).toBeGreaterThanOrEqual(4.5));
    for (const surface of ["surface-2", "surface-3"]) {
      for (const t of TONES)
        it(`--${t} on its ${mixPercent}% surface tint over --${surface} >= 4.5`, () =>
          expect(
            ratio(token(t), mixOver(token(t), token(surface), mixPercent / 100)),
          ).toBeGreaterThanOrEqual(4.5));
      it(`--accent (code text) on the 12% --accent-soft tint over --${surface} >= 4.5`, () =>
        expect(ratio(token("accent"), mixOver(token("accent"), token(surface), 0.12))).toBeGreaterThanOrEqual(4.5));
    }
    /* 083 T3: the StatCard / Tile / Badge / StaleBanner text on each tone's tint, laid over the surfaces
       a tile sits on: value --text, label --text-2, hint --text-3, and the tone's own icon colour. */
    for (const surface of ["bg", "surface-1", "surface-2"]) {
      for (const t of TONES) {
        const tint = () => mixOver(token(t), token(surface), mixPercent / 100);
        for (const body of BODY)
          it(`083 T3: --${body} on the ${t} tint over --${surface} >= 4.5`, () =>
            expect(ratio(token(body), tint())).toBeGreaterThanOrEqual(4.5));
        it(`083 T3: the --${t} icon on its own tint over --${surface} >= 4.5`, () =>
          expect(ratio(token(t), tint())).toBeGreaterThanOrEqual(4.5));
      }
    }
    for (const s of SURFACES)
      it(`083 T3: the --accent focus ring on --${s} >= 3`, () =>
        expect(ratio(token("accent"), token(s))).toBeGreaterThanOrEqual(3));
    /* end 083 T3 */
    it("idle send icon --text-3 on --surface-3 >= 3", () =>
      expect(ratio(token("text-3"), token("surface-3"))).toBeGreaterThanOrEqual(3));
  });
  return token;
}

const dark = suite("dark", DARK, 14);
const light = suite("light", LIGHT_ATTR, 8);

describe("theme plumbing", () => {
  it("declares both colour schemes", () => {
    expect(DARK).toMatch(/color-scheme:\s*dark/);
    expect(LIGHT_ATTR).toMatch(/color-scheme:\s*light/);
    expect(fence).toMatch(/@media \(prefers-color-scheme: light\)/);
  });
  it("the media-query light block and the data-theme light block are the same", () => {
    expect(normalise(LIGHT_MEDIA)).toBe(normalise(LIGHT_ATTR));
  });
  it("dark keeps its tint at 14% and light uses 8% for every tone", () => {
    for (const t of TONES) {
      expect(DARK).toContain(`--${t}-surface: color-mix(in srgb, var(--${t}) 14%, transparent)`);
      expect(LIGHT_ATTR).toContain(`--${t}-surface: color-mix(in srgb, var(--${t}) 8%, transparent)`);
      expect(DARK).toContain(`--${t}-edge: color-mix(in srgb, var(--${t}) 40%, transparent)`);
    }
  });
  it("dark --control-border is a 40% --text mix, at least 3:1 on --surface-2", () => {
    expect(DARK).toMatch(/--control-border:\s*color-mix\(in srgb,\s*var\(--text\)\s*40%,\s*transparent\)/);
    expect(ratio(mixOver(dark("text"), dark("surface-2"), 0.4), dark("surface-2"))).toBeGreaterThanOrEqual(3);
  });
  it("light --control-border is at least 3:1 on every surface that holds a control", () => {
    for (const s of ["surface-1", "surface-2"])
      expect(ratio(light("control-border"), light(s))).toBeGreaterThanOrEqual(3);
  });
  // 083 T3: --border-strong left the banned list; T1 made it the third border tier
  it("the deprecated alias tokens are gone, and nothing uses one", () => {
    expect(fence).not.toMatch(/DEPRECATED|--input-border|--panel:|--honey|--lav/);
    const rest = css.slice(css.indexOf("/* end tokens */"));
    expect(rest.match(/var\(--(panel|card|raised|muted|sub|faint|input-border|input-bg|accent-soft|focus|ring|glow|shadow|ok|ok-soft|ok-edge|warn|notice-bg|alert-bg|mine|on-mine|lav|lav-soft|honey|honey-bg|honey-text|pill-bg|card-edge|send|on-send|send-idle|send-idle-icon|nav-active-bg|nav-active-text|nav-underline|chip-bg|chip-border|chip-name|code-bg|code-text|log-bg|err-edge|err-chip-bg|err-chip-text|r-lg)[,)]/g) ?? []).toEqual([]);
  });
  // 083 T1: the new tokens. Border tiers are decoration (not text), so the pair is "ordered and visible":
  // each tier is at least as strong as the one before; the scrim darkens the page in both themes.
  it("border tiers get stronger, and the scrim is black, in every block", () => {
    for (const [name, b] of [["dark", DARK], ["light media", LIGHT_MEDIA], ["light attr", LIGHT_ATTR]] as const) {
      const alpha = (t: string) => {
        const m = b.match(new RegExp(`--${t}:\\s*rgb\\((\\d+) (\\d+) (\\d+) / ([0-9.]+)\\)`));
        if (!m) throw new Error(`${name}: --${t} missing or not rgb(r g b / a)`);
        return Number(m[4]);
      };
      expect(alpha("border-subtle"), name).toBeLessThanOrEqual(alpha("border"));
      expect(alpha("border"), name).toBeLessThanOrEqual(alpha("border-strong"));
      expect(b, name).toMatch(/--scrim:\s*rgb\(0 0 0 \/ /);
    }
  });
  it("no colour literal outside the fence", () => {
    const rest = css.slice(css.indexOf("/* end tokens */"));
    expect(rest.match(/#[0-9a-fA-F]{3,8}\b|rgba?\(\s*\d/g) ?? []).toEqual([]);
  });
});

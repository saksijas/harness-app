// @vitest-environment node
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// repolish Task 1: dark only. Every text/surface pair the app draws, at WCAG AA.
const css = readFileSync(new URL("./styles.css", import.meta.url), "utf8");
const fence = css.slice(0, css.indexOf("/* end tokens */"));

function token(name: string): string {
  const m = fence.match(new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6})`));
  if (!m) throw new Error(`token --${name} missing or not a #rrggbb literal`);
  return m[1] as string;
}

function lum(hex: string): number {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255) as [number, number, number];
  const lin = (c: number) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
}

export function ratio(a: string, b: string): number {
  const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p) as [number, number];
  return (x + 0.05) / (y + 0.05);
}

const SURFACES = ["bg", "surface-1", "surface-2", "surface-3"];
const BODY = ["text", "text-2", "text-3"];
const ON_FILL: [string, string][] = [
  ["on-accent", "accent"],
  ["on-danger", "danger"],
];
const STATUS_TEXT = ["working", "attention", "success", "danger", "accent"];

describe("dark tokens (repolish Task 1)", () => {
  it("has no light mode", () => {
    expect(css).not.toMatch(/prefers-color-scheme/);
    expect(css).toMatch(/color-scheme:\s*dark/);
  });
  for (const s of SURFACES)
    for (const t of BODY)
      it(`--${t} on --${s} ≥ 4.5`, () => expect(ratio(token(t), token(s))).toBeGreaterThanOrEqual(4.5));
  for (const [t, f] of ON_FILL)
    it(`--${t} on --${f} ≥ 4.5`, () => expect(ratio(token(t), token(f))).toBeGreaterThanOrEqual(4.5));
  for (const t of STATUS_TEXT)
    it(`--${t} as text on --surface-2 ≥ 4.5`, () =>
      expect(ratio(token(t), token("surface-2"))).toBeGreaterThanOrEqual(4.5));
  it("--text on --accent-bubble ≥ 4.5", () =>
    expect(ratio(token("text"), token("accent-bubble"))).toBeGreaterThanOrEqual(4.5));
  // Fix round 1: tint pairs and non-text contrast, mixed the way the CSS mixes.
  const rgb = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));
  const hex = (c: number[]) => "#" + c.map((v) => Math.round(v).toString(16).padStart(2, "0")).join("");
  const mixOver = (fg: string, bg: string, p: number) =>
    hex(rgb(fg).map((v, i) => v * p + (rgb(bg)[i] as number) * (1 - p)));
  function mixPct(alias: string, of: string): number {
    const m = fence.match(new RegExp(`--${alias}:\\s*color-mix\\(in srgb,\\s*var\\(--${of}\\)\\s*(\\d+)%,\\s*transparent\\)`));
    if (!m) throw new Error(`--${alias} is not color-mix(var(--${of}) N%, transparent)`);
    return Number(m[1]) / 100;
  }
  it("--danger on its 16% chip tint over --surface-2 ≥ 4.5", () =>
    expect(
      ratio(token("danger"), mixOver(token("danger"), token("surface-2"), mixPct("err-chip-bg", "danger"))),
    ).toBeGreaterThanOrEqual(4.5));
  it("--accent (code text) on the --accent-soft tint over --surface-2 ≥ 4.5", () =>
    expect(
      ratio(token("accent"), mixOver(token("accent"), token("surface-2"), mixPct("accent-soft", "accent"))),
    ).toBeGreaterThanOrEqual(4.5));
  it("--input-border (a --text mix) is ≥ 3:1 on --surface-2", () =>
    expect(
      ratio(mixOver(token("text"), token("surface-2"), mixPct("control-border", "text")), token("surface-2")),
    ).toBeGreaterThanOrEqual(3));
  it("--input-border aliases --control-border", () =>
    expect(fence).toMatch(/--input-border:\s*var\(--control-border\)/));
  it("idle send icon --text-3 on --surface-3 ≥ 3", () =>
    expect(ratio(token("text-3"), token("surface-3"))).toBeGreaterThanOrEqual(3));
  it("no colour literal outside the fence", () => {
    const rest = css.slice(css.indexOf("/* end tokens */"));
    expect(rest.match(/#[0-9a-fA-F]{3,8}\b|rgba?\(\s*\d/g) ?? []).toEqual([]);
  });
});

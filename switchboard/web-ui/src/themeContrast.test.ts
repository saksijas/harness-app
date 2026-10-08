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
const BODY = ["text", "text-2"];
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
  it("no colour literal outside the fence", () => {
    const rest = css.slice(css.indexOf("/* end tokens */"));
    expect(rest.match(/#[0-9a-fA-F]{3,8}\b|rgba?\(\s*\d/g) ?? []).toEqual([]);
  });
});

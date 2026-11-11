// @vitest-environment node
// 083 T3: what the primitives' CSS must say (jsdom does not load it; the browser
// half is e2e/gallery.spec.ts). Ways it fails: a shadow or gradient creeps in, a
// reduced-motion rule is missing, the focus ring is switched off, the global
// button rules beat .ui-b, the Board loses a breakpoint.
import { readdirSync, readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const dir = new URL("../../styles/primitives/", import.meta.url);
const files = readdirSync(dir);
const css = (f: string) => readFileSync(new URL(f, dir), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
const all = files.map(css).join("\n");

describe("primitives css", () => {
  it("is flat: no shadow, gradient or backdrop-filter", () => {
    expect(all).not.toMatch(/box-shadow|gradient\(|backdrop-filter/);
  });
  it("never turns the focus ring off on a whole element", () => {
    // the Row's stretched ::after carries its own 2px ring; the other primitives use the global one
    for (const f of files.filter((n) => n !== "row.css")) expect(css(f), f).not.toMatch(/outline:\s*(none|0)/);
    expect(css("row.css")).toMatch(/\.ui-row-main:focus-visible::after\s*{[^}]*outline:\s*2px solid var\(--accent\)/);
  });
  it("the pulse and the spinner stop under reduced motion", () => {
    expect(css("stepper.css")).toMatch(/prefers-reduced-motion: reduce\)\s*{[^}]*animation:\s*none/);
    expect(css("button.css")).toMatch(/prefers-reduced-motion: reduce\)\s*{[^}]*animation:\s*none/);
  });
  it("the Board is 1, 2 and 4 columns at the two breakpoints", () => {
    const b = css("board.css");
    expect(b).toMatch(/\.ui-board\s*{[^}]*repeat\(1,/);
    expect(b).toMatch(/min-width: 640px\)\s*{[^}]*repeat\(2,/);
    expect(b).toMatch(/min-width: 1024px\)\s*{[^}]*repeat\(4,/);
  });
  it("controls.css leaves .ui-b buttons alone", () => {
    const controls = readFileSync(new URL("../areas/controls.css", dir), "utf8");
    // :where(...) adds no specificity: `button:where(:not(.ui-b))` stays (0,0,1), like the old `button`
    expect(controls).toMatch(/button:where\(:not\(\.ui-b\)\),[^{]*\.button\s*{/);
    expect(controls).not.toMatch(/button:not\(\.ui-b\)/);
  });
});

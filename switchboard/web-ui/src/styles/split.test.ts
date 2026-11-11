// @vitest-environment node
// 083 C1: the split lost no rule. The snapshot is today's styles.css (taken at
// the split), compared on normalized text; tokens.css is the only file with a hex color.
import { readFileSync, readdirSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { allCss, importedFiles } from "./readCss";

const dir = new URL("./", import.meta.url);
const norm = (s: string) => s.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\s+/g, " ").trim();

describe("styles split (083 C1)", () => {
  it("keeps every rule of the old styles.css", () => {
    const old = readFileSync(new URL("split.snapshot.txt", dir), "utf8");
    // Split into top-level chunks on closing braces at depth 0 and compare as sets with counts.
    const chunks = (css: string) => {
      const out: string[] = [];
      let depth = 0, start = 0;
      const t = norm(css);
      for (let i = 0; i < t.length; i++) {
        if (t[i] === "{") depth++;
        else if (t[i] === "}" && --depth === 0) { out.push(t.slice(start, i + 1).trim()); start = i + 1; }
      }
      return out.sort();
    };
    expect(chunks(allCss())).toEqual(chunks(old));
  });

  it("imports every file under styles/ exactly once", () => {
    const files = importedFiles();
    const onDisk = [
      "tokens.css", "reset.css", "base.css",
      ...readdirSync(new URL("areas/", dir)).map((f) => `areas/${f}`),
    ];
    expect([...files].sort()).toEqual(onDisk.sort());
    expect(new Set(files).size).toBe(files.length);
  });

  it("only tokens.css has a hex color", () => {
    for (const f of importedFiles()) {
      const css = norm(readFileSync(new URL(f, dir), "utf8"));
      const hex = /#[0-9a-fA-F]{3,8}\b/.test(css.replace(/url\([^)]*\)/g, ""));
      expect(hex, f).toBe(f === "tokens.css");
    }
  });
});

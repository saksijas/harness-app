// @vitest-environment node
// 083 C1 guards. The one-time proof that the split lost no rule (every top-level rule of the
// old styles.css found in the new files) lives in commit b09701ef, which still holds
// split.snapshot.txt and the equality test; they were removed so later edits do not trip them.
import { readFileSync, readdirSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { importedFiles } from "./readCss";

const dir = new URL("./", import.meta.url);
const norm = (s: string) => s.replace(/\/\*[\s\S]*?\*\//g, "").replace(/\s+/g, " ").trim();

describe("styles split (083 C1)", () => {
  it("imports every file under styles/ exactly once", () => {
    const files = importedFiles();
    const onDisk = [
      "tokens.css", "reset.css", "base.css",
      ...readdirSync(new URL("areas/", dir)).map((f) => `areas/${f}`),
      ...readdirSync(new URL("primitives/", dir)).map((f) => `primitives/${f}`), // 083 T3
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

  it("declares the layer order, first", () => {
    const index = norm(readFileSync(new URL("index.css", dir), "utf8"));
    expect(index.startsWith("@layer reset, tokens, base, primitives, patterns, features, utilities;")).toBe(true);
  });
});

// @vitest-environment node
// 083 T4: no in-flow box-shadow in the CSS files Home owns (U4). A floating menu or
// button may take the one overlay token; nothing else.
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

describe("Home's CSS (083 T4)", () => {
  it("has no in-flow box-shadow in the files Home owns", () => {
    for (const f of ["home-tasks", "inbox", "action-card-queue", "home-board"]) {
      const css = readFileSync(new URL(`../styles/areas/${f}.css`, import.meta.url), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
      for (const m of css.matchAll(/box-shadow:\s*([^;}]*)/g)) expect(m[1], f).toBe("var(--shadow-overlay)");
    }
  });
});

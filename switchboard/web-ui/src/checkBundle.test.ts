/*
 * 083 F1: scripts/check-bundle.mjs fails when the entry chunk is over 300 KB.
 * Ways it can fail: it passes a 400 KB entry; it fails a small one; it
 * counts only part of the entry; it needs the real dist.
 */
import { execFileSync, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const script = join(process.cwd(), "scripts/check-bundle.mjs"); // vitest runs from web-ui/;

function fixture(entryBytes: number): string {
  const dist = mkdtempSync(join(tmpdir(), "bundle-"));
  mkdirSync(join(dist, ".vite"));
  mkdirSync(join(dist, "assets"));
  writeFileSync(join(dist, "assets/index-a.js"), "x".repeat(entryBytes));
  writeFileSync(join(dist, "assets/Page-b.js"), "y".repeat(500_000));
  writeFileSync(
    join(dist, ".vite/manifest.json"),
    JSON.stringify({
      "index.html": { file: "assets/index-a.js", isEntry: true },
      "src/pages/Page.tsx": { file: "assets/Page-b.js", isDynamicEntry: true },
    }),
  );
  return dist;
}

describe("check-bundle", () => {
  it("fails on a 400 KB entry", () => {
    const run = spawnSync("node", [script, fixture(400 * 1024)], { encoding: "utf8" });
    expect(run.status).toBe(1);
    expect(run.stderr).toMatch(/over the 300\.0 KB budget/);
  });
  it("passes a small entry beside big route chunks, and reports both sizes", () => {
    const out = execFileSync("node", [script, fixture(100 * 1024)], { encoding: "utf8" });
    expect(out).toMatch(/entry 100\.0 KB/);
    expect(out).toMatch(/total 588\.3 KB/);
  });
});

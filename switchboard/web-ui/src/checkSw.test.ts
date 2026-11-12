/*
 * 083 F1 fix: scripts/check-sw.mjs --precache-only fails when a JS or CSS
 * chunk of the build is not in sw.js's precache list (a route chunk missing
 * from the precache would not load offline).
 * Ways it can fail: it ignores a missing lazy chunk; it fails a complete list.
 */
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const script = join(process.cwd(), "scripts/check-sw.mjs"); // vitest runs from web-ui/

function fixture(precached: string[]): string {
  const dist = mkdtempSync(join(tmpdir(), "sw-"));
  mkdirSync(join(dist, ".vite"));
  mkdirSync(join(dist, "assets"));
  const files = ["assets/index-a.js", "assets/Tasks-b.js", "assets/index-c.css"];
  for (const f of files) writeFileSync(join(dist, f), "x");
  writeFileSync(
    join(dist, ".vite/manifest.json"),
    JSON.stringify({
      "index.html": { file: "assets/index-a.js", isEntry: true, css: ["assets/index-c.css"] },
      "src/pages/Tasks.tsx": { file: "assets/Tasks-b.js", isDynamicEntry: true },
    }),
  );
  writeFileSync(join(dist, "sw.js"), `precacheAndRoute([${precached.map((u) => `{url:"${u}",revision:null}`).join(",")}])`);
  return dist;
}

describe("check-sw precache coverage", () => {
  it("fails when a lazy chunk is missing from the precache", () => {
    const run = spawnSync("node", [script, fixture(["assets/index-a.js", "assets/index-c.css"]), "--precache-only"], { encoding: "utf8" });
    expect(run.status).toBe(1);
    expect(run.stderr).toMatch(/not in the precache.*assets\/Tasks-b\.js/);
  });
  it("passes when every JS and CSS file is listed", () => {
    const run = spawnSync(
      "node",
      [script, fixture(["assets/index-a.js", "assets/Tasks-b.js", "assets/index-c.css"]), "--precache-only"],
      { encoding: "utf8" },
    );
    expect(run.status).toBe(0);
  });
});

/*
 * 083 F1 fix: scripts/check-sw.mjs --precache-only fails when a JS or CSS
 * chunk of the build is not in sw.js's precache list (a route chunk missing
 * from the precache would not load offline).
 * Ways it can fail: it ignores a missing lazy chunk; it fails a complete list.
 */
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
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

/*
 * 086 T8 (R41): `--push-only` checks that sw.js imports exactly push-sw.js and
 * that push-sw.js handles push and notificationclick only.
 * Ways it can fail: it refuses the one allowed import; it lets a fetch
 * handler, caching or a second import through; a comment hides or trips it.
 */
const PUSH_SW = readFileSync(join(process.cwd(), "public/push-sw.js"), "utf8");
const LOADER = "s=l,importScripts(l),e()";

function pushFixture(sw: string, pushSw: string | null): string {
  const dist = mkdtempSync(join(tmpdir(), "sw-push-"));
  writeFileSync(join(dist, "sw.js"), sw);
  if (pushSw !== null) writeFileSync(join(dist, "push-sw.js"), pushSw);
  return dist;
}

const check = (dist: string) => spawnSync("node", [script, dist, "--push-only"], { encoding: "utf8" });

describe("check-sw push script", () => {
  it("passes the real push-sw.js imported once", () => {
    const run = check(pushFixture(`${LOADER};importScripts("push-sw.js");`, PUSH_SW));
    expect(run.stderr).toBe("");
    expect(run.status).toBe(0);
  });
  it("refuses a second import or none", () => {
    expect(check(pushFixture(`importScripts("push-sw.js");importScripts("evil.js");`, PUSH_SW)).stderr).toMatch(
      /exactly push-sw\.js/,
    );
    expect(check(pushFixture(LOADER, PUSH_SW)).stderr).toMatch(/exactly push-sw\.js, found none/);
  });
  it("refuses a fetch handler in push-sw.js", () => {
    const run = check(
      pushFixture(`importScripts("push-sw.js")`, `${PUSH_SW}\nself.addEventListener("fetch", (e) => e.respondWith(fetch(e.request)));`),
    );
    expect(run.status).toBe(1);
    expect(run.stderr).toMatch(/only handle push and notificationclick, found fetch/);
    expect(run.stderr).toMatch(/a fetch handler/);
  });
  it("refuses onfetch and caching", () => {
    const onfetch = check(pushFixture(`importScripts("push-sw.js")`, `${PUSH_SW}\nself.onfetch = () => {};`));
    expect(onfetch.stderr).toMatch(/a fetch handler/);
    const cache = check(pushFixture(`importScripts("push-sw.js")`, `${PUSH_SW}\ncaches.open("x");`));
    expect(cache.stderr).toMatch(/caching/);
  });
  it("refuses a push handler in sw.js itself and a missing push-sw.js", () => {
    const own = check(pushFixture(`importScripts("push-sw.js");self.addEventListener("push",()=>{})`, PUSH_SW));
    expect(own.stderr).toMatch(/must not handle push itself/);
    expect(check(pushFixture(`importScripts("push-sw.js")`, null)).stderr).toMatch(/push-sw\.js is missing/);
  });
});

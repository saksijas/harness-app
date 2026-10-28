import { createServer } from "node:net";
import { defineConfig, devices } from "@playwright/test";

/** A free local port, chosen once: the config is loaded again in the worker
 * process, which must see the same port (it inherits the environment). */
async function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      server.close(() => resolve(typeof address === "object" && address ? address.port : 0));
    });
  });
}

process.env.SWITCHBOARD_E2E_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_PORT);

// The M2b end-to-end flow against the real daemon (tests/e2e/m2b_server.py)
// serving the built dashboard. `pnpm run e2e` builds first, then runs this.
// Screenshots and traces go to test-results/ (git-ignored, never compared).
export default defineConfig({
  testDir: "e2e",
  // M4 Task 24: the M4 browser flow has its own server (playwright.m4.config.ts).
  // M4L Task 15: so does the M4L flow (playwright.m4l.config.ts).
  // M4b Task 20: and the M4b flow (playwright.m4b.config.ts).
  // M4R Task 13: and the M4R phone flow (playwright.m4r.config.ts).
  // P1 and P2 have their own servers too (playwright.p1/p2.config.ts).
  // Chat UI: and the M5 flow (playwright.m5.config.ts); against this server it
  // fails at its first step, so `pnpm run e2e` ignores it like the others.
  // 031 Task 14: the M4, M4R and M5 flows (Deliver's) are gone with Deliver.
  // gate: every other spec has its own config and server (p2b, p2c, p5a and
  // the look-* specs were never added to the old ignore list), so this one
  // runs the M2b flow alone.
  testMatch: "m2b.spec.ts",
  outputDir: "test-results/m2b", // gate: its own folder; "test-results" itself held every other config's results, and a run wiped them
  timeout: 90_000,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: `http://localhost:${PORT}`,
    // What `tailscale serve` adds to every request in production (no sign-in:
    // user decision). The daemon's require_login checks it on every route.
    extraHTTPHeaders: { "Tailscale-User-Login": "me@example.com" },
    // The service worker would serve the cached shell; the flow tests the
    // server. The worker's own rules are checked by scripts/check-sw.mjs.
    serviceWorkers: "block",
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: {
    command: `uv run python -m tests.e2e.m2b_server --port ${PORT}`,
    cwd: "..",
    url: `http://localhost:${PORT}/_test/health`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
  },
});

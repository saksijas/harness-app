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

process.env.SWITCHBOARD_E2E_P1_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_P1_PORT);

// The Phase 1 browser flow (web-ui/e2e/p1.spec.ts), at phone (390x844) and
// desktop (1280x800) width, against the real daemon (tests/e2e/p1_server.py)
// serving the built dashboard. `pnpm run e2e:p1` builds first, then runs
// this. UTC and en-US so every visible text is the same on any host. Facts go
// to tests/e2e/artifacts/p1_browser.e2e.json through the server. Each Phase 1
// task adds its tests to p1.spec.ts.
export default defineConfig({
  testDir: "e2e",
  testMatch: "p1.spec.ts",
  // one world serves both projects in order (phone, then desktop)
  fullyParallel: false,
  outputDir: "test-results/p1",
  timeout: 180_000,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: `http://localhost:${PORT}`,
    // What `tailscale serve` adds to every request in production (no sign-in).
    extraHTTPHeaders: { "Tailscale-User-Login": "me@example.com" },
    // The service worker would serve the cached shell; the flow tests the server.
    serviceWorkers: "block",
    trace: "on",
    timezoneId: "UTC",
    locale: "en-US",
    // A locator that never matches fails fast instead of eating the test timeout.
    actionTimeout: 15_000,
  },
  projects: [
    {
      name: "phone",
      use: { ...devices["Desktop Chrome"], viewport: { width: 390, height: 844 } },
    },
    {
      name: "desktop",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1280, height: 800 } },
    },
  ],
  webServer: {
    command: `uv run python -m tests.e2e.p1_server --port ${PORT}`,
    cwd: "..",
    url: `http://localhost:${PORT}/_test/health`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
  },
});

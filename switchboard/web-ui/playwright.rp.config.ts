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

process.env.SWITCHBOARD_E2E_RP_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_RP_PORT);

// The repolish browser flow (repolish Tasks 12 and 26): the shell, the run
// page's story and the raw log's redaction (phases 0-1), then the Inbox, the
// chat's crew and cards, Settings, the palette and the keyboard map (phases
// 2-5), at phone (390x844) and desktop (1280x800) width, against the real
// daemon (tests/e2e/rp_server.py on the repolish E2E world) serving the built
// dashboard. `pnpm run e2e:rp` builds first, then runs this. UTC and en-US so
// every visible text is the same on any host. Screenshots go to
// screenshots/rp/{project}-{page}.png (git-ignored, kept, never compared,
// for the operator's review); the facts go to
// tests/e2e/artifacts/rp_browser.e2e.json through the server.
export default defineConfig({
  testDir: "e2e",
  testMatch: "rp.spec.ts",
  // one world serves both projects in order (phone, then desktop)
  fullyParallel: false,
  outputDir: "test-results/rp",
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
      // P2e Task 1: 44px hit areas apply to coarse pointers only, so the phone
      // project has a touch screen.
      use: { ...devices["Desktop Chrome"], viewport: { width: 390, height: 844 }, hasTouch: true },
    },
    {
      name: "desktop",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1280, height: 800 } },
    },
  ],
  webServer: {
    command: `uv run python -m tests.e2e.rp_server --port ${PORT}`,
    cwd: "..",
    url: `http://localhost:${PORT}/_test/health`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
  },
});

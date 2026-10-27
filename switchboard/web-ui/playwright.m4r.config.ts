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

process.env.SWITCHBOARD_E2E_M4R_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_M4R_PORT);

// The M4R phone flow (Task 13, scenario 10): the second-stall question card
// -> Continue -> the task's Health card (bars, stalls) and the run's
// heartbeat line -> the cap question -> Extend, against the real daemon, run
// manager, heartbeat, stall policy and caps (tests/e2e/m4r_server.py on the
// M4R E2E harness) serving the built dashboard; 031 Task 14 review p2: on a
// manual run (it drove a delivery), with M4's long-path cap card test.
// `pnpm run e2e:m4r` builds first, then runs this. Phone width (390 px)
// throughout, UTC and en-US so every visible text is the same on any host.
// Screenshots and the trace go to test-results/m4r/ (git-ignored, kept,
// never compared); the facts go to tests/e2e/artifacts/m4r_browser.e2e.json
// through the server.
export default defineConfig({
  testDir: "e2e",
  testMatch: "m4r.spec.ts",
  outputDir: "test-results/m4r",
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
  ],
  webServer: {
    command: `uv run python -m tests.e2e.m4r_server --port ${PORT}`,
    cwd: "..",
    url: `http://localhost:${PORT}/_test/health`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
  },
});

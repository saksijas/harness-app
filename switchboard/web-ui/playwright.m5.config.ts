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

process.env.SWITCHBOARD_E2E_M5_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_M5_PORT);

// The M5 browser flow (Task 16): the LangGraph position on the task page,
// against the real daemon, delivery engine and LangGraph executor
// (tests/e2e/m5_server.py: M4's World with executor="langgraph", real graph
// saves) serving the built dashboard. A delivery is asked for in the chat,
// planned, approved on the phone, built and validated; on the desktop the
// task page shows the chip and the opened graph panel (m5-graph.png) and
// Settings the acceptance table; back on the phone neither widens the page,
// a long id or reason wraps; the review finishes and the chip reads
// "finished". `pnpm run e2e:m5` builds first, then runs this. The project
// starts at phone width (390 px); the spec resizes the window where the
// flow says desktop. UTC and en-US so every visible text is the same on any
// host. Screenshots and the trace go to test-results/m5/ (git-ignored, kept,
// never compared); the facts go to tests/e2e/artifacts/m5_browser.e2e.json
// through the server.
export default defineConfig({
  testDir: "e2e",
  testMatch: "m5.spec.ts",
  outputDir: "test-results/m5",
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
    command: `uv run python -m tests.e2e.m5_server --port ${PORT}`,
    cwd: "..",
    url: `http://localhost:${PORT}/_test/health`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
  },
});

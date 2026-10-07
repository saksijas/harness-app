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

process.env.SWITCHBOARD_E2E_M4B_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_M4B_PORT);

// The M4b browser flow (Task 20): a stack review requested from the
// dashboard (the wrong order refused, the suggested order taken) -> the
// reviewers' results filling live -> export -> a PR moves -> Check now ->
// stale -> Rerun (refused until restacked) -> snapshot 2 running, against
// the real daemon and stack-review engine (tests/e2e/m4b_server.py, on the
// M4b E2E harness's StackWorld) serving the built dashboard. `pnpm run
// e2e:m4b` builds first, then runs this. Phone width (390 px) throughout.
// Screenshots and the trace go to test-results/m4b/ (git-ignored, kept,
// never compared); the facts go to tests/e2e/artifacts/m4b_browser.e2e.json
// through the server.
export default defineConfig({
  testDir: "e2e",
  testMatch: "m4b.spec.ts",
  outputDir: "test-results/m4b",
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
    command: `uv run python -m tests.e2e.m4b_server --port ${PORT}`,
    cwd: "..",
    url: `http://localhost:${PORT}/_test/health`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
  },
});

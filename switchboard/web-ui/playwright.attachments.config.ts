import { existsSync } from "node:fs";
import { createServer } from "node:net";
import { chromium, defineConfig, devices } from "@playwright/test";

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

/** Chromium's launch flags: none, unless a macOS sandbox (an agent's
 * Seatbelt profile) refuses the Mach port its child processes check in
 * with; then one process. Any other launch failure is left to the spec. */
async function chromiumArgs(): Promise<string> {
  if (!existsSync(chromium.executablePath())) return ""; // the spec skips
  try {
    await (await chromium.launch()).close();
    return "";
  } catch (error) {
    if (!/bootstrap_check_in .*MachPortRendezvousServer/.test(String(error))) return "";
    return "--single-process --no-zygote";
  }
}

process.env.SWITCHBOARD_E2E_ATTACHMENTS_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_ATTACHMENTS_PORT);
process.env.SWITCHBOARD_E2E_CHROMIUM_ARGS ??= await chromiumArgs();
const launchOptions = { args: process.env.SWITCHBOARD_E2E_CHROMIUM_ARGS.split(" ").filter(Boolean) };

// The chat attachments checks (web-ui/e2e/attachments.spec.ts) at phone (390x844) and
// desktop (1280x800) width. They run against the M2b world (the real API
// and the built dashboard, the orchestrator on): tests.e2e.attachments_server.
// `pnpm run e2e:attachments` builds first. UTC and en-US.
// Screenshots go to e2e/screens/attachments-*.png (committed, never compared).
export default defineConfig({
  testDir: "e2e",
  testMatch: "attachments.spec.ts",
  // one world serves both projects in order (phone, then desktop)
  fullyParallel: false,
  outputDir: "test-results/attachments",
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
    launchOptions,
  },
  projects: [
    {
      name: "phone",
      use: { ...devices["Desktop Chrome"], viewport: { width: 390, height: 844 }, hasTouch: true },
    },
    {
      name: "desktop",
      use: { ...devices["Desktop Chrome"], viewport: { width: 1280, height: 800 } },
    },
  ],
  webServer: {
    command: `uv run python -m tests.e2e.attachments_server --port ${PORT}`, // the M2b world plus the attachments controls
    cwd: "..",
    url: `http://localhost:${PORT}/_test/health`,
    reuseExistingServer: false,
    timeout: 120_000,
    stdout: "pipe",
    stderr: "pipe",
  },
});

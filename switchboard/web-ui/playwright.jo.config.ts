import { createServer } from "node:net";
import { defineConfig, devices } from "@playwright/test";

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

process.env.SWITCHBOARD_E2E_JO_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_JO_PORT);

// 083 T8: the Jo look in a real browser. No daemon: `vite preview` serves the
// built app under /app/ and each spec answers /api from fixtures
// (e2e/jo-fixtures.ts), with a frozen clock and no animation, so a shot is the
// same twice. Baselines: e2e/__screenshots__/083/ (macOS Chromium; regenerate
// with `pnpm e2e:jo --update-snapshots`). `pnpm run e2e:jo` builds first.
export default defineConfig({
  testDir: "e2e",
  testMatch: ["look-jo.spec.ts", "gallery.spec.ts"],
  outputDir: "test-results/jo",
  snapshotPathTemplate: "e2e/__screenshots__/083/{arg}-{projectName}{ext}",
  timeout: 120_000,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  expect: { toHaveScreenshot: { animations: "disabled", caret: "hide", scale: "css", maxDiffPixelRatio: 0.002 } },
  use: {
    baseURL: `http://localhost:${PORT}`,
    serviceWorkers: "block",
    timezoneId: "UTC",
    locale: "en-US",
    actionTimeout: 15_000,
  },
  projects: [
    { name: "phone", use: { ...devices["Desktop Chrome"], viewport: { width: 390, height: 844 }, hasTouch: true } },
    { name: "desktop", use: { ...devices["Desktop Chrome"], viewport: { width: 1280, height: 800 } } },
  ],
  webServer: {
    command: `pnpm exec vite preview --port ${PORT} --strictPort`,
    url: `http://localhost:${PORT}/app/`,
    reuseExistingServer: false,
    timeout: 60_000,
    // 087 final fix: never the live daemon, never a login header
    env: { SWITCHBOARD_URL: "http://127.0.0.1:9", VITE_DEV_LOGIN: "" },
  },
});

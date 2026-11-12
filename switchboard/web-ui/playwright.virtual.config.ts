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

process.env.SWITCHBOARD_E2E_VIRTUAL_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_VIRTUAL_PORT);

// 083 F1 fix: the long lists in a real browser. No daemon: `vite preview`
// serves the built app under /app/ and the spec answers /api itself
// (e2e/virtual-lists.spec.ts). `pnpm run e2e:virtual` builds first.
export default defineConfig({
  testDir: "e2e",
  testMatch: ["virtual-lists.spec.ts", "run-follow.spec.ts"], // 083 T6: run-follow.spec.ts (083 T8: gallery.spec.ts moved to playwright.jo.config.ts, which holds the baselines)
  outputDir: "test-results/virtual",
  timeout: 90_000,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: `http://localhost:${PORT}`,
    serviceWorkers: "block",
    timezoneId: "UTC",
    locale: "en-US",
    actionTimeout: 15_000,
  },
  projects: [
    { name: "desktop", use: { ...devices["Desktop Chrome"], viewport: { width: 1280, height: 800 } } },
    { name: "phone", use: { ...devices["Desktop Chrome"], viewport: { width: 390, height: 844 }, hasTouch: true } },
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

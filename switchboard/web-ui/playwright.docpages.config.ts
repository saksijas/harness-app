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

process.env.SWITCHBOARD_E2E_DOCPAGES_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_DOCPAGES_PORT);
// the stand-in daemon (e2e/docpages-server.mjs): vite preview proxies /api to it, never to a real one
process.env.SWITCHBOARD_E2E_DOCPAGES_API_PORT ??= String(await freePort());
const API_PORT = Number(process.env.SWITCHBOARD_E2E_DOCPAGES_API_PORT);

// 087 T9 (spec Tests, Playwright): the doc pages shots, a copy of playwright.ux.config.ts. No daemon:
// `vite preview` serves the built app under /app/; the spec answers /api from fixtures, and serves T5's
// rendered pages (e2e/fixtures/087/*.html) from a route that adds the production headers (Core's CSP
// sandbox, nosniff, CORP, no-referrer). A frozen clock and no animation, so a shot is the same twice.
// Baselines: e2e/__screenshots__/087/ (macOS Chromium; regenerate with
// `pnpm e2e:docpages --update-snapshots`). `pnpm run e2e:docpages` builds first.
export default defineConfig({
  testDir: "e2e",
  testMatch: ["docpages-*.spec.ts"],
  outputDir: "test-results/docpages",
  snapshotPathTemplate: "e2e/__screenshots__/087/{arg}-{projectName}{ext}",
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
  webServer: [
    {
      command: `node e2e/docpages-server.mjs ${API_PORT}`,
      url: `http://127.0.0.1:${API_PORT}/health`,
      reuseExistingServer: false,
      timeout: 30_000,
    },
    {
      command: `pnpm exec vite preview --port ${PORT} --strictPort`,
      url: `http://localhost:${PORT}/app/`,
      reuseExistingServer: false,
      timeout: 60_000,
      env: { SWITCHBOARD_URL: `http://127.0.0.1:${API_PORT}` },
    },
  ],
});

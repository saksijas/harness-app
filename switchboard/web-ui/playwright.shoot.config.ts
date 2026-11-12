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

process.env.SWITCHBOARD_E2E_SHOOT_PORT ??= String(await freePort());
const PORT = Number(process.env.SWITCHBOARD_E2E_SHOOT_PORT);

// 083 T2: screenshots of one route (SHOOT_ROUTE) for the switchboard-ui skill.
// Same pattern as playwright.virtual.config.ts: `vite preview` serves the built
// app under /app/ and the spec answers /api itself. Run via
// .agents/skills/switchboard-ui/scripts/shoot.sh.
export default defineConfig({
  testDir: "e2e",
  testMatch: ["shoot.spec.ts"],
  outputDir: "test-results/shoot",
  timeout: 60_000,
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
  webServer: {
    command: `pnpm exec vite preview --port ${PORT} --strictPort`,
    url: `http://localhost:${PORT}/app/`,
    reuseExistingServer: false,
    timeout: 60_000,
    // 087 final fix: never the live daemon, never a login header
    env: { SWITCHBOARD_URL: "http://127.0.0.1:9", VITE_DEV_LOGIN: "" },
  },
  projects: [{ name: "shoot", use: { ...devices["Desktop Chrome"] } }],
});

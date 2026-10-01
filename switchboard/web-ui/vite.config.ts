import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// The daemon serves the build under /app/ on its own origin. In `npm run dev`
// the API is proxied to a local daemon; VITE_DEV_LOGIN is sent as the
// Tailscale login header that `tailscale serve` adds in production.
const daemon = process.env.SWITCHBOARD_URL ?? "http://127.0.0.1:8700";
const devHeaders = { "Tailscale-User-Login": process.env.VITE_DEV_LOGIN ?? "" };

export default defineConfig({
  base: "/app/",
  plugins: [react()],
  server: {
    proxy: {
      "/api": { target: daemon, headers: devHeaders },
    },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    restoreMocks: true,
  },
});

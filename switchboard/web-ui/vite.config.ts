import { readFileSync } from "node:fs";
import react from "@vitejs/plugin-react";
import { VitePWA } from "vite-plugin-pwa";
import { defineConfig } from "vitest/config";

// The daemon serves the build under /app/ on its own origin. In `pnpm run dev`
// the API is proxied to a local daemon; VITE_DEV_LOGIN is sent as the
// Tailscale login header that `tailscale serve` adds in production.
const daemon = process.env.SWITCHBOARD_URL ?? "http://127.0.0.1:8700";
const devHeaders = { "Tailscale-User-Login": process.env.VITE_DEV_LOGIN ?? "" };
const { version } = JSON.parse(
  readFileSync(new URL("package.json", import.meta.url), "utf8"),
) as { version: string };

export default defineConfig({
  base: "/app/",
  define: { __APP_VERSION__: JSON.stringify(version) },
  plugins: [
    react(),
    // Installable app shell. No Web Push (user decision): the service worker
    // only precaches the build; scripts/check-sw.mjs verifies the output.
    VitePWA({
      registerType: "autoUpdate",
      injectRegister: "script-defer",
      includeManifestIcons: false, // the glob below already precaches them
      manifest: {
        name: "Switchboard",
        short_name: "Switchboard",
        description: "Watch and steer coding agents",
        start_url: "/app/",
        scope: "/app/",
        display: "standalone",
        background_color: "#eaf2f7",
        theme_color: "#eaf2f7",
        icons: [
          { src: "icons/icon-192.png", sizes: "192x192", type: "image/png" },
          {
            src: "icons/icon-512.png",
            sizes: "512x512",
            type: "image/png",
            purpose: "any",
          },
        ],
      },
      workbox: {
        // Precache the app shell only. No runtime caching: requests to /api
        // (data and the SSE stream) and /auth are never answered by the
        // service worker (network only).
        globPatterns: ["**/*.{js,css,html,png,webmanifest}"],
        navigateFallback: "/app/index.html",
        navigateFallbackAllowlist: [/^\/app\//],
        navigateFallbackDenylist: [/^\/api\//, /^\/auth\//],
        runtimeCaching: [],
        cleanupOutdatedCaches: true,
        // A new build takes over at once (the shell is one bundle, so an open
        // page keeps working); the next navigation loads the new shell.
        skipWaiting: true,
        clientsClaim: true,
      },
    }),
  ],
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

import { randomBytes } from "node:crypto"; // 075 Task 2
import { readFileSync } from "node:fs";
import react from "@vitejs/plugin-react";
import { VitePWA } from "vite-plugin-pwa";
import type { Plugin } from "vite"; // 075 Task 2
import { defineConfig } from "vitest/config";

// The daemon serves the build under /app/ on its own origin. In `pnpm run dev`
// the API is proxied to a local daemon; VITE_DEV_LOGIN is sent as the
// Tailscale login header that `tailscale serve` adds in production.
const daemon = process.env.SWITCHBOARD_URL ?? "http://127.0.0.1:8700";
const devHeaders = { "Tailscale-User-Login": process.env.VITE_DEV_LOGIN ?? "" };
// 087 final fix: `vite preview` (every Playwright config) would reuse
// server.proxy and reach the live daemon on :8700. Preview proxies only to an
// explicit SWITCHBOARD_URL; without one it points at the discard port, so a
// spec that forgot a route fails instead of reading the live daemon.
const previewDaemon = process.env.SWITCHBOARD_URL ?? "http://127.0.0.1:9";
const { version } = JSON.parse(
  readFileSync(new URL("package.json", import.meta.url), "utf8"),
) as { version: string };

// 075 Task 2: each `vite build` gets an id, compiled in as __BUILD_ID__ and
// written to dist/version.json; the open page compares the two
// (src/lib/newerBuild.tsx). `vite` (dev) and vitest use "dev": no check.
function buildId(): Plugin {
  let id = "dev";
  return {
    name: "switchboard-build-id",
    config(_, { command }) {
      if (command === "build") id = `${Date.now().toString(36)}-${randomBytes(4).toString("hex")}`;
      return { define: { __BUILD_ID__: JSON.stringify(id) } };
    },
    generateBundle() {
      if (id !== "dev") this.emitFile({ type: "asset", fileName: "version.json", source: `${JSON.stringify({ build: id })}\n` });
    },
  };
}
// end 075 Task 2

export default defineConfig({
  base: "/app/",
  build: {
    manifest: true, // 083 F1/T2: scripts/check-bundle.mjs reads dist/.vite/manifest.json
    rolldownOptions: {
      output: {
        // 083 F1/T1: React changes rarely; apart from the entry it stays cached across deploys
        codeSplitting: { groups: [{ name: "react", test: /node_modules[\\/](react|react-dom|scheduler)[\\/]/ }] },
      },
    },
  },
  define: { __APP_VERSION__: JSON.stringify(version) },
  plugins: [
    react(),
    buildId(), // 075 Task 2
    // Installable app shell. The service worker precaches the build and
    // (086 T8) imports one script, public/push-sw.js: a push and a tap on its
    // notification, nothing else (no fetch handler, no caching). Push stays
    // off unless the daemon's config has it; scripts/check-sw.mjs verifies
    // the output.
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
        // Precache the whole build (shell and every route chunk; check-sw.mjs
        // fails when one is missing). No runtime caching: requests to /api
        // (data and the SSE stream) and /auth are never answered by the
        // service worker (network only).
        globPatterns: ["**/*.{js,css,html,png,webmanifest}"],
        globIgnores: ["vendor/**"], /* 087 T8: the headless renderer's Mermaid, never the app's */
        navigateFallback: "/app/index.html",
        navigateFallbackAllowlist: [/^\/app\//],
        navigateFallbackDenylist: [/^\/api\//, /^\/auth\//],
        runtimeCaching: [],
        importScripts: ["push-sw.js"], // 086 T8: R41, exactly this one
        cleanupOutdatedCaches: true,
        // A new build takes over at once and drops the old precache. An open tab
        // that then asks for an old lazy chunk fails; ChunkErrorBoundary (routes,
        // New task, More) shows Reload, the palette and key map just stay shut.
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
  preview: {
    proxy: {
      "/api": { target: previewDaemon, headers: devHeaders }, // 087 final fix
    },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    restoreMocks: true,
  },
});

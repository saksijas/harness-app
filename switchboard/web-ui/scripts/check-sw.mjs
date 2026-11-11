// Run after `vite build` (part of `pnpm run build`). The end-to-end test blocks
// the service worker, so its rules are checked here, on the built files:
// - 083 F1 fix: every JS and CSS chunk of the build is in the precache list
//   (route chunks must load offline);
// - dist/sw.js never answers /api or /auth (no runtime caching; the one
//   navigation fallback is limited to /app/ and denies /api/ and /auth/), so
//   API data, the SSE stream and errors always come from the network;
// - it loads no extra scripts and handles no push (no Web Push: user decision);
// - a new build takes over at once (skipWaiting + clientsClaim);
// - dist/registerSW.js registers it with scope /app/;
// - dist/manifest.webmanifest makes the app installable (start_url and scope
//   /app/, standalone, 192 and 512 PNG icons that exist in dist).
// - 075 Task 2: dist/version.json carries this bundle's build id (the reload
//   bar compares the two).
import { existsSync, readFileSync, readdirSync } from "node:fs"; // 075 Task 2: readdirSync

// 083 F1 fix: `node scripts/check-sw.mjs [dist-dir] [--precache-only]` (the
// flag runs only the offline-coverage check; the test uses it on a fixture).
const args = process.argv.slice(2);
const precacheOnly = args.includes("--precache-only");
const dirArg = args.find((a) => !a.startsWith("--"));
const dist = dirArg ? new URL(`file://${dirArg.replace(/\/?$/, "/")}`) : new URL("../dist/", import.meta.url);
const read = (name) => readFileSync(new URL(name, dist), "utf8");

const sw = read("sw.js");
const problems = [];

// 083 F1 fix: every route is its own chunk, so the page works offline only if
// every JS and CSS file in the build is in the precache list. Vite's manifest
// (build.manifest) names them; dist/assets is checked too.
{
  const files = new Set();
  const addAll = (list) => list?.forEach((f) => /\.(js|css)$/.test(f) && files.add(f));
  if (existsSync(new URL(".vite/manifest.json", dist))) {
    for (const c of Object.values(JSON.parse(read(".vite/manifest.json")))) {
      addAll([c.file, ...(c.css ?? [])]);
    }
  }
  if (existsSync(new URL("assets/", dist))) addAll(readdirSync(new URL("assets/", dist)).map((f) => `assets/${f}`));
  const missing = [...files].filter((f) => !sw.includes(`"${f}"`));
  if (files.size === 0) problems.push("no JS or CSS files found to check against the precache");
  if (missing.length) problems.push(`not in the precache (offline would break): ${missing.join(", ")}`);
}
if (precacheOnly) {
  if (problems.length) {
    console.error(`dist/sw.js: ${problems.join("; ")}`);
    process.exit(1);
  }
  process.exit(0);
}
const register = read("registerSW.js");
const manifest = JSON.parse(read("manifest.webmanifest"));

const routes = sw.match(/registerRoute\(/g) ?? [];
if (routes.length !== 1 || !sw.includes("NavigationRoute")) {
  problems.push(`expected exactly one (navigation) route, found ${routes.length}`);
}
for (const strategy of ["NetworkFirst", "CacheFirst", "StaleWhileRevalidate", "NetworkOnly"]) {
  if (sw.includes(strategy)) problems.push(`unexpected runtime strategy ${strategy}`);
}
if (!sw.includes("allowlist:[/^\\/app\\//]")) {
  problems.push("navigation fallback must be limited to /app/");
}
if (!sw.includes("denylist:[/^\\/api\\//,/^\\/auth\\//]")) {
  problems.push("navigation fallback must deny /api/ and /auth/");
}
// The workbox loader calls importScripts(variable) for its own chunk; a
// literal argument would be an extra handler script (the brief's push-sw.js).
if (/importScripts\(\s*["'`]/.test(sw)) problems.push("sw.js must not import other scripts");
if (/addEventListener\(\s*["'](push|notificationclick)["']/.test(sw)) {
  problems.push("sw.js must not handle push notifications");
}
if (!sw.includes("skipWaiting()") || !sw.includes("clientsClaim()")) {
  problems.push("a new service worker must take over at once (skipWaiting, clientsClaim)");
}
if (!register.includes("/app/sw.js") || !register.includes("scope: '/app/'")) {
  problems.push("service worker must be /app/sw.js with scope /app/");
}

if (manifest.start_url !== "/app/" || manifest.scope !== "/app/") {
  problems.push("manifest start_url and scope must be /app/");
}
if (manifest.display !== "standalone") problems.push("manifest display must be standalone");
for (const size of ["192x192", "512x512"]) {
  const icon = (manifest.icons ?? []).find((i) => i.sizes === size && i.type === "image/png");
  if (!icon) problems.push(`manifest has no ${size} PNG icon`);
  else if (!existsSync(new URL(icon.src, dist))) problems.push(`icon ${icon.src} is not in dist`);
}

// 075 Task 2: the open page compares its own id with dist/version.json's
// (src/lib/newerBuild.tsx), so the file must exist and carry this bundle's id.
if (!existsSync(new URL("version.json", dist))) problems.push("dist/version.json is missing");
else {
  const id = JSON.parse(read("version.json")).build;
  const bundle = readdirSync(new URL("assets/", dist)).filter((f) => f.endsWith(".js"));
  if (typeof id !== "string" || !id || id === "dev") problems.push("dist/version.json has no build id");
  else if (!bundle.some((f) => read(`assets/${f}`).includes(id))) {
    problems.push("dist/version.json's build id is not in the bundle");
  }
}
// end 075 Task 2

if (problems.length) {
  console.error(`dist/sw.js: ${problems.join("; ")}`);
  process.exit(1);
}
console.log(
  "dist/sw.js: every JS and CSS chunk precached, /api and /auth untouched, scope /app/; manifest installable",
);

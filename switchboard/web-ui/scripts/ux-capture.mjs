// P5a Task 6: the UX reviewer's eyes. Core (sb/improve/ux.py) starts a demo
// daemon and calls this with its address:
//   node scripts/ux-capture.mjs --base http://127.0.0.1:PORT/app --out DIR --routes '["/inbox", ...]'
// For each route at phone (390x844) and desktop (1280x800) size it saves a PNG
// and runs axe, keeping serious and critical violations. It writes
// DIR/result.json: {shots: [{route, size, file}], axe: [{route, size, id, impact, help, nodes}]}.
// Exit 3: no browser could be launched (Core records "skipped: no browser").
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { parseArgs } from "node:util";
import AxeBuilder from "@axe-core/playwright";
import { chromium } from "@playwright/test";

const SIZES = {
  phone: { width: 390, height: 844 },
  desktop: { width: 1280, height: 800 },
};
const SEVERE = new Set(["serious", "critical"]);

const { values } = parseArgs({
  options: { base: { type: "string" }, out: { type: "string" }, routes: { type: "string" } },
});
const routes = JSON.parse(values.routes ?? "[]");
mkdirSync(values.out, { recursive: true });

let browser;
try {
  browser = await chromium.launch();
} catch (err) {
  console.error(`no browser: ${String(err).slice(0, 200)}`);
  process.exit(3);
}

const slug = (route) => route.replace(/^\/+/, "").replace(/[^A-Za-z0-9]+/g, "-") || "home";
const result = { shots: [], axe: [] };
try {
  for (const [size, viewport] of Object.entries(SIZES)) {
    const context = await browser.newContext({
      viewport,
      timezoneId: "UTC",
      locale: "en-US",
      serviceWorkers: "block",
      // What `tailscale serve` adds to every request in production.
      extraHTTPHeaders: { "Tailscale-User-Login": "me@example.com" },
    });
    for (const route of routes) {
      const page = await context.newPage();
      await page.goto(values.base.replace(/\/+$/, "") + route, { waitUntil: "networkidle" });
      const file = `${slug(route)}-${size}.png`;
      await page.screenshot({ path: join(values.out, file), fullPage: true });
      result.shots.push({ route, size, file });
      const axe = await new AxeBuilder({ page }).analyze();
      for (const v of axe.violations) {
        if (SEVERE.has(v.impact)) {
          result.axe.push({
            route, size, id: v.id, impact: v.impact, help: v.help, nodes: v.nodes.length,
          });
        }
      }
      await page.close();
    }
    await context.close();
  }
} finally {
  await browser.close();
}
writeFileSync(join(values.out, "result.json"), JSON.stringify(result));

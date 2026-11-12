import { appendFileSync, mkdirSync, readFileSync } from "node:fs";
import { test } from "@playwright/test";
import { needChromium } from "./look";

// 083 T2: one route, two sizes, two themes, into /tmp/shoot/. Not a test of the
// page; it fails only when the page cannot be loaded. See the switchboard-ui skill.
needChromium();

const ROUTE = process.env.SHOOT_ROUTE ?? "/";
const OUT = process.env.SHOOT_OUT ?? "/tmp/shoot/manual"; // shoot.sh gives a per-run folder
const SIZES = [
  { width: 390, height: 844, hasTouch: true },
  { width: 1280, height: 800, hasTouch: false },
];
// What the API answers: empty Home-shaped data. Any other path is a 404. A route that needs more points
// SHOOT_API at a JSON file mapping an /api path to its body; it wins over these.
const counts = { needs_you: 0, working: 0, done: 0, idle: 0 };
const FIXTURES: Record<string, unknown> = {
  "/api/board": { columns: { needs_you: [], working: [], done: [], idle: [] }, counts, capacity: [], idle_shown: false },
  "/api/overview": { queue: [], drafts: [], runs: [], pending_questions: 0, last_event_id: 1, needs_you: 0 },
  "/api/inbox/items": { items: [], needs_you: 0 },
  "/api/task-list": { rows: [], done_count: 0 },
  "/api/linear/issues": [],
  "/api/github-issues/issues": [],
  "/api/feed/unread": { count: 0 },
  ...(process.env.SHOOT_API ? JSON.parse(readFileSync(process.env.SHOOT_API, "utf8")) : {}),
};
const THEMES = ["dark", "light"] as const;
const slug = ROUTE.replace(/[^a-z0-9]+/gi, "-").replace(/^-|-$/g, "") || "home";

for (const size of SIZES) {
  for (const theme of THEMES) {
    test(`${ROUTE} ${theme} ${size.width}x${size.height}`, async ({ browser }) => {
      mkdirSync(OUT, { recursive: true });
      const context = await browser.newContext({
        viewport: { width: size.width, height: size.height },
        hasTouch: size.hasTouch,
        colorScheme: theme,
        serviceWorkers: "block",
      });
      await context.addInitScript((t) => localStorage.setItem("sb.theme", t), theme);
      const page = await context.newPage();
      page.on("pageerror", (e) => console.log(`page error: ${e.message}`));
      await page.route("**/api/**", (route) => {
        const path = new URL(route.request().url()).pathname;
        if (path === "/api/events") return route.abort();
        // a path with no fixture is a 404, so a page shows its error state, not a crash
        if (!(path in FIXTURES)) {
          appendFileSync(`${OUT}/404.txt`, `${path}\n`); // shoot.sh lists these at the end
          return route.fulfill({ status: 404, json: { detail: "no fixture" } });
        }
        return route.fulfill({ json: FIXTURES[path] });
      });
      await page.goto(`/app${ROUTE === "/" ? "/" : ROUTE}`);
      await page.waitForLoadState("networkidle");
      await page.screenshot({ path: `${OUT}/${slug}-${theme}-${size.width}x${size.height}.png`, fullPage: true });
      await context.close();
    });
  }
}

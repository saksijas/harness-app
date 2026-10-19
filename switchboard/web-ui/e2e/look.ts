// Pair Task 16 (ruling L11): what every Look spec shares. `checkPage` is the
// Phase 2c helper, moved here (p2c.spec.ts imports it).
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, test, type Page } from "@playwright/test";

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";

/** Skip the spec when Chromium is missing (fail under CI). Call at the top. */
export function needChromium(): void {
  if (existsSync(chromium.executablePath())) return;
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

/** No sideways scroll, and no serious or critical axe violation. */
export async function checkPage(page: Page, name: string): Promise<void> {
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(sideways, `${name}: page scrolls sideways`).toBe(false);
  const { violations } = await new AxeBuilder({ page }).analyze();
  const bad = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(
    bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`),
    `${name}: axe`,
  ).toEqual([]);
}

/** POST a seed route once per server (both projects share one daemon); the
 * answer is cached in test-results/, keyed by the server's port. */
export async function seed<T = Record<string, Record<string, string>>>(
  request: APIRequestContext,
  route: string,
): Promise<T> {
  const file = `test-results/look-seed-${process.env.SWITCHBOARD_E2E_LOOK_PORT}-${route.replace(/\W+/g, "_")}.json`;
  if (existsSync(file)) return JSON.parse(readFileSync(file, "utf8")) as T;
  const response = await request.post(route, { data: {} });
  expect(response.ok(), `${route}: ${response.status()}`).toBeTruthy();
  const seeded = (await response.json()) as T;
  mkdirSync("test-results", { recursive: true });
  writeFileSync(file, JSON.stringify(seeded));
  return seeded;
}

/** e2e/screens/look-<name>-<scheme>-<who>.png (committed, never compared). */
export async function shoot(page: Page, name: string, scheme: "dark" | "light", who: string): Promise<void> {
  await page.screenshot({ path: `e2e/screens/look-${name}-${scheme}-${who}.png`, fullPage: true });
}

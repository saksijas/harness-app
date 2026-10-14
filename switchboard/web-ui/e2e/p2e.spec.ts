import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, test, type Page } from "@playwright/test";

// Phase 2e browser checks, against the M2b world (a seeded delivery).
// Each Phase 2e task adds its tests here, fenced `// P2e Task <n>`.

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

async function control(request: APIRequestContext, path: string, data: unknown) {
  const response = await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()}`).toBeTruthy();
  return response.json();
}

/** The world seeds once; the desktop project reads the ids the phone project saw. */
const SEEDED = "test-results/p2e-seed.json";
async function seedDelivery(request: APIRequestContext): Promise<{ delivered: string; gate: string }> {
  if (existsSync(SEEDED)) return JSON.parse(readFileSync(SEEDED, "utf8"));
  const seeded = await control(request, "/_test/deliveries", {});
  mkdirSync("test-results", { recursive: true });
  writeFileSync(SEEDED, JSON.stringify(seeded));
  return seeded;
}

/** No sideways scroll, and no serious or critical axe violation. */
export async function checkPage(page: Page, name: string) {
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

// P2e Task 1: the .rail collision, light and dark.
// Ways it can fail, written first:
// 1. the delivery timeline is squeezed to the nav rail's 88px (shared `.rail`);
// 2. the desktop nav rail loses its width or its links when renamed;
// 3. light mode: the OS setting is ignored, or the saved choice loses to it;
// 4. a theme paints wrong on a page (axe contrast), or the page scrolls sideways.
test("delivery timeline is wider than the nav rail, in light and dark", async ({ page, request }, info) => {
  const seeded = await seedDelivery(request);
  const desktop = info.project.name === "desktop";
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto(`/app/tasks/${seeded.delivered}`);
    const timeline = page.getByRole("list", { name: "Delivery phases" });
    await expect(timeline.getByRole("link", { name: "PR #1" })).toBeVisible();
    const width = (await timeline.boundingBox())?.width ?? 0;
    if (desktop) {
      expect(width, "timeline squeezed to the nav rail width").toBeGreaterThan(88);
      const rail = await page.locator(".nav-rail").boundingBox();
      expect(rail?.width).toBe(88);
      await expect(page.locator(".nav-rail").getByRole("link")).toHaveCount(4);
    } else {
      expect(width).toBeGreaterThan(300);
      await expect(page.locator(".nav-rail")).toHaveCount(0);
    }
    const bg = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
    expect(bg).toBe(scheme === "light" ? "rgb(244, 248, 251)" : "rgb(11, 11, 13)");
    await checkPage(page, `delivery ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2e-t1-delivery-${scheme}-${info.project.name}.png`, fullPage: true });
  }
});

test("the saved theme beats the OS setting, and system follows it", async ({ page }) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/app/inbox");
  await page.evaluate(() => localStorage.setItem("sb.theme", "light"));
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  expect(await page.evaluate(() => getComputedStyle(document.body).backgroundColor)).toBe("rgb(244, 248, 251)");
  await checkPage(page, "inbox forced light");
  await page.evaluate(() => localStorage.setItem("sb.theme", "dark"));
  await page.emulateMedia({ colorScheme: "light" });
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  expect(await page.evaluate(() => getComputedStyle(document.body).backgroundColor)).toBe("rgb(11, 11, 13)");
});
// end P2e Task 1

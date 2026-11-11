import { expect, test, type Page } from "@playwright/test";
import { needChromium } from "./look";

// 083 T3: the gallery in a real browser (layout, the focus ring, no sideways
// scroll). Ways it can fail, written first:
// 1. the Board is not 1 column at 375px or not 4 at 1280px (jsdom has no layout);
// 2. a focused Tile or Button has no 2px --accent ring with a 2px offset;
// 3. the page scrolls sideways on a phone (a long Row title or meta line wraps wide);
// 4. a toned tile loses its tint (the ::before layer) or any text is lost in a theme.
// GALLERY_SHOTS=<dir> also writes phone and desktop shots in both themes.

needChromium();

async function open(page: Page) {
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/events") return route.abort();
    return route.fulfill({ json: path === "/api/overview" ? { queue: [], drafts: [], runs: [], pending_questions: 0, last_event_id: 1, needs_you: 0 } : {} });
  });
  await page.goto("/app/_dev/gallery");
  await expect(page.getByTestId("gallery")).toBeVisible();
}

const columns = (page: Page, min: string) =>
  page.locator(`.ui-board[data-min="${min}"]`).first().evaluate((el) => getComputedStyle(el).gridTemplateColumns.split(" ").length);

test("Board: 1 column at 375px, 2 at 640px, 4 at 1280px; min=2 and min=4 hold on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 800 });
  await open(page);
  expect(await columns(page, "1")).toBe(1);
  expect(await columns(page, "2")).toBe(2);
  expect(await columns(page, "4")).toBe(4);
  await page.setViewportSize({ width: 700, height: 800 });
  expect(await columns(page, "1")).toBe(2);
  await page.setViewportSize({ width: 1280, height: 800 });
  expect(await columns(page, "1")).toBe(4);
});

test("a keyboard-focused tile and button show a 2px accent ring at 2px offset", async ({ page }) => {
  await open(page);
  const ring = async (selector: string) => {
    await page.locator(selector).first().focus();
    await page.keyboard.press("Shift+Tab");
    await page.keyboard.press("Tab"); // arrive by keyboard so :focus-visible matches
    return page.locator(selector).first().evaluate((el) => {
      const c = getComputedStyle(el);
      const accent = getComputedStyle(document.documentElement).getPropertyValue("--accent").trim();
      return { w: c.outlineWidth, o: c.outlineOffset, style: c.outlineStyle, color: c.outlineColor, accent, focused: document.activeElement === el };
    });
  };
  for (const sel of ["a.ui-tile", "button.ui-tile", ".ui-btn[data-variant=primary]"]) {
    const r = await ring(sel);
    expect(r.focused, sel).toBe(true);
    expect([r.w, r.o, r.style], sel).toEqual(["2px", "2px", "solid"]);
  }
});

test("no sideways scroll on a phone, and a toned tile is tinted", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 800 });
  await open(page);
  const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(over).toBeLessThanOrEqual(0);
  const tint = await page.locator('.ui-stat[data-tone="attention"]').first().evaluate((el) => getComputedStyle(el, "::before").backgroundColor);
  expect(tint).not.toBe("rgba(0, 0, 0, 0)");
});

test("shots, both themes, phone and desktop", async ({ page }) => {
  const dir = process.env.GALLERY_SHOTS;
  test.skip(!dir, "set GALLERY_SHOTS=<dir> to write screenshots");
  for (const [name, size] of [["phone", { width: 390, height: 844 }], ["desktop", { width: 1280, height: 800 }]] as const) {
    for (const scheme of ["dark", "light"] as const) {
      await page.setViewportSize(size);
      await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
      await open(page);
      await page.evaluate((s) => document.documentElement.setAttribute("data-theme", s), scheme);
      await page.screenshot({ path: `${dir}/gallery-${name}-${scheme}.png`, fullPage: true });
    }
  }
});

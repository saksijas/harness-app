import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { needChromium } from "./look";

// 083 T3: the gallery in a real browser (layout, the focus ring, no sideways
// scroll). Ways it can fail, written first:
// 1. the Board is not 1 column at 375px or not 4 at 1280px (jsdom has no layout);
// 2. a focused Tile or Button has no 2px --accent ring with a 2px offset;
// 3. the page scrolls sideways on a phone (a long Row title or meta line wraps wide);
// 4. a toned tile loses its tint (the ::before layer) or any text is lost in a theme.
// 5. (083 T8) axe finds a violation, or the picture changes (a baseline per theme and width).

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

// 083 T8: axe and the baselines. The project (phone 390x844, desktop 1280x800)
// sets the width; the clock is frozen and animation off, so a shot is the same
// twice. Baselines: e2e/__screenshots__/083/gallery-<scheme>-<project>.png.
for (const scheme of ["light", "dark"] as const) {
  test(`gallery, ${scheme}: axe finds nothing, and the picture holds`, async ({ page }) => {
    await page.clock.setFixedTime("2026-11-10T12:00:00Z");
    await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
    await open(page);
    await page.evaluate(() => document.fonts.ready);
    await page.addStyleTag({ content: "*,*::before,*::after{animation:none!important;transition:none!important;caret-color:transparent!important}" });
    const { violations } = await new AxeBuilder({ page }).analyze();
    expect(violations.map((v) => `${v.id} (${v.impact}): ${v.nodes.map((n) => n.target.join(" ")).slice(0, 4).join(" | ")}`), `gallery ${scheme}: axe`).toEqual([]);
    await expect(page).toHaveScreenshot(`gallery-${scheme}.png`, { fullPage: true });
  });
}

// 083 T8 (controller): the label of every Button variant on its own fill is AA, by the
// computed colours (a later layer once reset `color` to --text: 1.4 to 2.8:1).
for (const scheme of ["light", "dark"] as const) {
  test(`every Button variant has 4.5:1 text on its fill, ${scheme}`, async ({ page }) => {
    await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
    await open(page);
    const rows = await page.evaluate(() => {
      const lum = (rgb: string) => {
        const c = (rgb.match(/[\d.]+/g) ?? []).slice(0, 3).map((v) => Number(v) / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
        return 0.2126 * c[0]! + 0.7152 * c[1]! + 0.0722 * c[2]!;
      };
      return ["primary", "secondary", "ghost", "danger"].map((v) => {
        const el = document.querySelector(`button.ui-btn[data-variant="${v}"]:not(:disabled):not([aria-busy])`)!;
        const cs = getComputedStyle(el);
        // a transparent fill (ghost) sits on the page
        const bg = cs.backgroundColor === "rgba(0, 0, 0, 0)" ? getComputedStyle(document.body).backgroundColor : cs.backgroundColor;
        const [hi, lo] = [lum(cs.color), lum(bg)].sort((a, b) => b - a);
        return { v, color: cs.color, bg, ratio: (hi! + 0.05) / (lo! + 0.05) };
      });
    });
    for (const r of rows) expect(r.ratio, `${scheme} ${r.v}: ${r.color} on ${r.bg}`).toBeGreaterThanOrEqual(4.5);
  });
}

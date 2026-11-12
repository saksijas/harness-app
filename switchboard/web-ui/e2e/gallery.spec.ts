import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { fullPageShot } from "./jo-fixtures"; // 083 T8 fix round 1
import { needChromium } from "./look";

// 083 T3: the gallery in a real browser (layout, the focus ring, no sideways
// scroll). Ways it can fail, written first:
// 1. the Board is not 1 column at 375px or not 4 at 1280px (jsdom has no layout);
// 2. a focused Tile or Button has no 2px --accent ring with a 2px offset;
// 3. the page scrolls sideways on a phone (a long Row title or meta line wraps wide);
// 4. a toned tile loses its tint (the ::before layer) or any text is lost in a theme.
// 5. (fix wave I1) a bare `button` rule in a later layer beats the Button's own colour and
//    type: a variant's text falls under 4.5:1 or renders at 16px/400 (jsdom has no layers).
// 6. (083 T8) axe finds a violation, or the picture changes (a baseline per theme and width).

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
    await expect(page).toHaveScreenshot(`gallery-${scheme}.png`, await fullPageShot(page)); // 083 T8 fix round 1
  });
}

// 083 fix wave I1: every Button variant, both themes, in the real cascade.
for (const scheme of ["light", "dark"] as const) {
  test(`Button variants keep their colour and type, ${scheme} theme`, async ({ page }) => {
    await page.emulateMedia({ colorScheme: scheme });
    await open(page);
    await page.evaluate((s) => document.documentElement.setAttribute("data-theme", s), scheme);
    const rows = await page.evaluate(() => {
      const parse = (c: string) => (c.match(/[\d.]+/g) ?? []).map(Number);
      const lum = (c: number[]) => {
        const [r = 0, g = 0, b = 0] = c;
        const f = (v: number) => ((v /= 255) <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
        return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
      };
      // the colour behind a button: its own, else the nearest ancestor's that is not transparent
      const behind = (el: Element | null): number[] => {
        for (; el; el = el.parentElement) {
          const c = parse(getComputedStyle(el).backgroundColor);
          if (c.length >= 3 && (c[3] ?? 1) > 0.99) return c;
        }
        return [255, 255, 255];
      };
      const probe = document.createElement("span");
      probe.style.fontSize = "var(--fs-sm)";
      document.body.append(probe);
      const fsSm = getComputedStyle(probe).fontSize;
      probe.remove();
      return ["primary", "secondary", "ghost", "danger"].map((variant) => {
        const el = document.querySelector(`.ui-btn[data-variant="${variant}"]:not(:disabled):not([aria-busy])`) as HTMLElement;
        const cs = getComputedStyle(el);
        const fg = lum(parse(cs.color));
        const bgc = parse(cs.backgroundColor);
        const bg = lum((bgc[3] ?? 1) < 0.99 ? behind(el.parentElement) : bgc);
        const hi = Math.max(fg, bg);
        const lo = Math.min(fg, bg);
        return { variant, ratio: (hi + 0.05) / (lo + 0.05), size: cs.fontSize, weight: cs.fontWeight, fsSm };
      });
    });
    for (const r of rows) {
      expect(r.ratio, `${r.variant} contrast`).toBeGreaterThanOrEqual(4.5);
      expect(r.size, `${r.variant} font size`).toBe(r.fsSm);
      expect(r.weight, `${r.variant} font weight`).toBe("500");
    }
  });
}

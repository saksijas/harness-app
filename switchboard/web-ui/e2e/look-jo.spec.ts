import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { fullPageShot, openPage } from "./jo-fixtures";
import { needChromium } from "./look";

// 083 T8: the Jo look in a real browser, on Home, Agents, Tasks, Worktrees,
// Sessions and Settings (and Task detail for the shots), light and dark, at
// 390px and 1280px (the config's two projects). Fixtures, a frozen clock, no daemon.
//
// Ways it can fail, written first:
// 1. a page scrolls sideways (a long title or row does not wrap);
// 2. a text pair (--text, --text-2, --text-3 on the page and surface fills, or a
//    button's label on its fill) falls under AA, or axe finds a violation;
// 3. a tile or card has a box-shadow (the Jo look is flat);
// 4. Inter is missing from a page (the font file did not load, or a rule fell
//    back to the system stack), or the terminal look is not monospace.
// Screenshots: the baselines in e2e/__screenshots__/083/ (see page-shots below).

needChromium();

// [name, route, a text that is on screen only once the fixture data has loaded]
const PAGES = [
  ["home", "/", "Rate limit the API"],
  ["agents", "/agents", "Login bug"],
  ["tasks", "/tasks", "Invoice export"],
  ["worktrees", "/worktrees", "Docs drift"],
  ["sessions", "/workspace", "Login bug"],
  ["settings", "/settings/general", "me@example.com"],
] as const;
const SHOT_PAGES = [...PAGES, ["task-detail", "/tasks/t_build", "Notebook"]] as const;
const SCHEMES = ["light", "dark"] as const;

/** A cleared page is shown when its content, not a skeleton, is on screen. */
async function settled(page: Page, text: string): Promise<void> {
  await expect(page.getByText(text).first()).toBeVisible();
  await expect(page.locator("[aria-busy=true], .skeleton")).toHaveCount(0);
  await page.evaluate(() => document.fonts.ready);
}

const lum = (raw: string) => {
  const hex = raw.length === 4 ? `#${raw[1]}${raw[1]}${raw[2]}${raw[2]}${raw[3]}${raw[3]}` : raw;
  const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * c[0]! + 0.7152 * c[1]! + 0.0722 * c[2]!;
};
const ratio = (a: string, b: string) => {
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi! + 0.05) / (lo! + 0.05);
};

for (const [name, path, text] of PAGES) {
  for (const scheme of SCHEMES) {
    test(`${name}, ${scheme}: no sideways scroll, AA, no tile shadow, Inter, axe clean`, async ({ page }) => {
      await openPage(page, path, scheme);
      await settled(page, text);

      // 1. no horizontal scroll
      const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      expect(over, `${name}: scrolls sideways by ${over}px`).toBeLessThanOrEqual(0);

      // 2. AA on the token pairs the page uses (axe checks the rendered pairs below)
      const t = await page.evaluate(() => {
        const css = getComputedStyle(document.documentElement);
        const v = (n: string) => css.getPropertyValue(n).trim();
        return Object.fromEntries(["--bg", "--surface-1", "--surface-2", "--text", "--text-2", "--text-3", "--accent", "--on-accent", "--danger", "--attention", "--success", "--working"].map((n) => [n, v(n)]));
      }) as Record<string, string>;
      const pairs: [string, string][] = [];
      for (const fg of ["--text", "--text-2", "--text-3", "--accent", "--danger", "--attention", "--success", "--working"]) {
        for (const bg of ["--bg", "--surface-1", "--surface-2"]) pairs.push([fg, bg]);
      }
      pairs.push(["--on-accent", "--accent"]);
      for (const [fg, bg] of pairs) {
        expect(ratio(t[fg]!, t[bg]!), `${scheme}: ${fg} on ${bg} (${t[fg]} on ${t[bg]})`).toBeGreaterThanOrEqual(4.5);
      }

      // 3. flat: no box-shadow at rest on a tile or a card
      const shadows = await page.evaluate(() =>
        [...document.querySelectorAll<HTMLElement>('.ui-tile, .ui-stat, [class*="card"]')]
          .map((el) => ({ cls: el.className.toString().slice(0, 60), s: getComputedStyle(el).boxShadow }))
          .filter((x) => x.s !== "none"),
      );
      expect(shadows, `${name}: shadowed tiles or cards`).toEqual([]);
      if (name === "home" || name === "tasks" || name === "agents" || name === "worktrees") {
        expect(await page.locator(".ui-stat").count(), `${name}: StatCards shown`).toBeGreaterThan(0);
      }

      // 4. Inter outside the terminal look
      const fonts = await page.evaluate(() => {
        const family = (sel: string) => {
          const el = document.querySelector(sel);
          return el ? getComputedStyle(el).fontFamily : null;
        };
        return { body: family("body"), h1: family("h1"), button: family("button"), loaded: document.fonts.check('16px "Inter Variable"') };
      });
      for (const [what, family] of [["body", fonts.body], ["h1", fonts.h1], ["button", fonts.button]] as const) {
        if (family !== null) expect(family, `${name}: ${what} font`).toMatch(/^"?Inter Variable/);
      }
      expect(fonts.loaded, `${name}: Inter Variable is loaded`).toBe(true);

      // 2 (again). axe: contrast on what is drawn, and every other rule
      const { violations } = await new AxeBuilder({ page }).analyze();
      expect(violations.map((v) => `${v.id} (${v.impact}): ${v.nodes.map((n) => n.target.join(" ")).slice(0, 4).join(" | ")}`), `${name} ${scheme}: axe`).toEqual([]);
    });
  }
}

test("the terminal look is monospace in the chat thread; the rest of the page stays Inter", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("sb.look", "terminal"));
  await openPage(page, "/chat", "dark");
  await expect(page.locator(".chat .messages")).toBeAttached();
  const f = await page.evaluate(() => ({
    look: document.documentElement.getAttribute("data-look"),
    thread: getComputedStyle(document.querySelector(".chat .messages")!).fontFamily,
    nav: getComputedStyle(document.querySelector("nav")!).fontFamily,
  }));
  expect(f.look).toBe("terminal");
  expect(f.thread).toMatch(/ui-monospace|SF Mono|JetBrains Mono|monospace/);
  expect(f.nav).toMatch(/^"?Inter Variable/);
});

// The baselines: every page above plus Task detail, both themes, both widths.
for (const [name, path, text] of SHOT_PAGES) {
  for (const scheme of SCHEMES) {
    test(`shot ${name}-${scheme}`, async ({ page }) => {
      await openPage(page, path, scheme);
      await settled(page, text);
      await expect(page).toHaveScreenshot(`${name}-${scheme}.png`, await fullPageShot(page)); // 083 T8 fix round 1
    });
  }
}

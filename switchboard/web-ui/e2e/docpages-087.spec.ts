import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { NOW, answer, fullPageShot } from "./jo-fixtures";
import { needChromium } from "./look";
import { DP_DOC, DP_DOC_V1, PAUSED, docList, makeableList } from "../src/test/docPagesFixtures";

// 087 T9 (spec Tests, Playwright; R14-R23, R26, R37): the four kinds of doc
// page Core renders (T5's fixtures, e2e/fixtures/087/, rendered by Core's own
// templates with T4's real SVGs) served the way the daemon serves them, and
// the dashboard's docs page, at 390 px and 1280 px (the config's two
// projects), light and dark. Fixtures, a frozen clock, no daemon. Baselines:
// e2e/__screenshots__/087/ (macOS Chromium, as 083's and 086's).
//
// Ways it can fail, written first:
// 1. a page runs something: a script element survives, or the page loads
//    anything beyond itself (a font, an image, a stylesheet, a prefetch);
// 2. the production CSP (sandbox, default-src 'none', inline style only)
//    breaks the look: a style or a figure that only worked without it;
// 3. a page scrolls sideways on a phone (a table, a figure, a long code
//    term), or axe finds a violation (contrast in the dark scheme, headings);
// 4. `#tab-decisions` shows another panel, or no panel, or the wrong tab
//    underlined;
// 5. "Open" on the docs page does not land on the page, or a sibling link
//    (`spec.html`) resolves outside the doc;
// 6. the docs page's states (waiting, failed, soft-flagged, withheld,
//    paused, Make pages) do not hold their picture.

needChromium();

const SCHEMES = ["light", "dark"] as const;
const KINDS = ["briefing", "spec", "review", "questions"] as const;
const FIXTURES = resolve(process.cwd(), "e2e/fixtures/087");
const PID = "dp_0000000fix01";
const pageUrl = (name: string) => `/api/doc-pages/${PID}/${name}.html`;

// The daemon's headers for a page (web/doc_pages_api.py HEADERS; checked
// there by tests/e2e/test_087_doc_pages_route.py).
const CSP =
  "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'";
const HEADERS = {
  "content-type": "text/html; charset=utf-8",
  "content-security-policy": CSP,
  "x-content-type-options": "nosniff",
  "cross-origin-resource-policy": "same-origin",
  "referrer-policy": "no-referrer",
  "cache-control": "private, max-age=3600",
};

/** Serve the fixture pages as the daemon does: `/{id}` redirects to
 * `{id}/briefing.html`, `/{id}/{name}.html` is the sibling of the same doc,
 * anything else under the page is a 404. Returns every URL the page asked for. */
async function servePages(page: Page, { sandbox = true } = {}): Promise<string[]> {
  const asked: string[] = [];
  page.on("request", (r) => asked.push(new URL(r.url()).pathname + new URL(r.url()).hash));
  const headers = sandbox ? HEADERS : { ...HEADERS, "content-security-policy": CSP.replace("sandbox; ", "") };
  await page.route(`**/api/doc-pages/${PID}**`, (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === `/api/doc-pages/${PID}`)
      return route.fulfill({ status: 307, headers: { location: `${PID}/briefing.html` } });
    const m = new RegExp(`^/api/doc-pages/${PID}/(briefing|spec|review|questions)\\.html$`).exec(path);
    if (!m) return route.fulfill({ status: 404, body: "No such page, or it is not ready." });
    return route.fulfill({ status: 200, headers, body: readFileSync(`${FIXTURES}/${m[1]}.html`) });
  });
  return asked;
}

async function openDocPage(page: Page, name: string, scheme: "light" | "dark", hash = "", sandbox = true): Promise<string[]> {
  await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
  const asked = await servePages(page, { sandbox });
  await page.goto(pageUrl(name) + hash);
  return asked;
}

/** axe needs its own script to run, which the CSP's `sandbox` forbids (it
 * hangs). So axe reads the same bytes in a second tab served with the same
 * CSP minus `sandbox`; the shot and the inert checks keep the full header. */
async function axeUnsandboxed(page: Page, name: string, scheme: "light" | "dark", what: string, hash = ""): Promise<void> {
  const tab = await page.context().newPage();
  await openDocPage(tab, name, scheme, hash, false);
  await axe(tab, what);
  await tab.close();
}

async function noSideways(page: Page, what: string): Promise<void> {
  const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(over, `${what}: scrolls sideways by ${over}px`).toBeLessThanOrEqual(0);
}

async function axe(page: Page, what: string): Promise<void> {
  const { violations } = await new AxeBuilder({ page }).analyze();
  expect(violations.map((v) => `${v.id} (${v.impact}): ${v.nodes.map((n) => n.target.join(" ")).slice(0, 4).join(" | ")}`), `${what}: axe`).toEqual([]);
}

/** Nothing ran and nothing loaded: zero script elements, and the only
 * request is the page itself. */
async function inert(page: Page, asked: string[], name: string): Promise<void> {
  expect(await page.evaluate(() => document.scripts.length), `${name}: scripts`).toBe(0);
  expect(await page.locator("script, iframe, object, embed, link[rel], img[src]:not([src^='data:'])").count(), `${name}: loaders`).toBe(0);
  expect(asked.map((u) => u.replace(/#.*$/, "")), `${name}: requests`).toEqual([pageUrl(name)]);
}

for (const scheme of SCHEMES) {
  for (const kind of KINDS) {
    test(`${kind} page, ${scheme}: inert under the production CSP, no sideways scroll, axe clean, the picture holds`, async ({ page }) => {
      const asked = await openDocPage(page, kind, scheme);
      await expect(page.locator("h1").first()).toBeVisible();
      // the CSP meta is Core's first element in <head> (R23), the header the daemon's
      expect(await page.locator("head > meta").first().getAttribute("http-equiv")).toBe("Content-Security-Policy");
      await inert(page, asked, kind);
      await noSideways(page, kind);
      await axeUnsandboxed(page, kind, scheme, `${kind} ${scheme}`);
      await expect(page).toHaveScreenshot(`${kind}-${scheme}.png`, { fullPage: true });
    });
  }

  test(`spec page at #tab-decisions, ${scheme}: only the Decisions panel shows`, async ({ page }) => {
    const asked = await openDocPage(page, "spec", scheme, "#tab-decisions");
    const shown = await page.locator(".panel").evaluateAll((els) => els.filter((e) => getComputedStyle(e).display !== "none").map((e) => e.id));
    expect(shown).toEqual(["tab-decisions"]);
    await expect(page.locator("#tab-decisions h2").first()).toBeVisible();
    await inert(page, asked, "spec");
    await noSideways(page, "spec #tab-decisions");
    await axeUnsandboxed(page, "spec", scheme, `spec #tab-decisions ${scheme}`, "#tab-decisions");
    await expect(page).toHaveScreenshot(`spec-decisions-${scheme}.png`, { fullPage: true });
  });
}

// --- the dashboard's docs page ------------------------------------------------

type DocsWorld = { list: unknown; made?: string[] };

async function openDocs(page: Page, docId: string, scheme: "light" | "dark", world: DocsWorld): Promise<void> {
  await page.clock.setFixedTime(NOW);
  await page.emulateMedia({ colorScheme: scheme, reducedMotion: "reduce" });
  await answer(page);
  await page.route("**/api/doc-pages**", (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    if (req.method() === "POST" && path === "/api/doc-pages/make") {
      world.made?.push(req.postData() ?? "");
      return route.fulfill({ status: 202, json: { doc_id: docId, queued: ["dp_000000000a11"], requested: false } });
    }
    if (path === "/api/doc-pages") return route.fulfill({ json: world.list });
    return route.fallback();
  });
  await page.goto(`/app/docs/${encodeURIComponent(docId)}`);
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await expect(page.locator("[aria-busy=true], .skeleton")).toHaveCount(0);
  await page.evaluate(() => document.fonts.ready);
  await page.addStyleTag({ content: "*,*::before,*::after{animation:none!important;transition:none!important;caret-color:transparent!important}" });
}

/** Every visible button and link-button is at least 44 x 44 on a phone. */
async function tapSized(page: Page, what: string): Promise<void> {
  const sizes = await page.locator(".dp-page-view .ui-btn").evaluateAll((els) =>
    els
      .map((e) => ({ name: (e.getAttribute("aria-label") ?? e.textContent ?? "").trim(), r: e.getBoundingClientRect() }))
      .filter((x) => x.r.width > 0 && x.r.height > 0)
      .map((x) => ({ name: x.name, w: Math.round(x.r.width), h: Math.round(x.r.height) })),
  );
  for (const s of sizes) expect(s.w >= 44 && s.h >= 44, `${what}: "${s.name}" is ${s.w} x ${s.h}`).toBe(true);
}

const DOCS_STATES: { name: string; docId: string; list: () => unknown; sees: string }[] = [
  { name: "docs-latest", docId: DP_DOC, list: () => docList(), sees: "Not for sharing yet: 1 finding (internal host in Q1 context)" },
  { name: "docs-older", docId: DP_DOC_V1, list: () => docList(), sees: "Held back: 2 findings" },
  { name: "docs-paused", docId: DP_DOC, list: () => docList({ paused: PAUSED }), sees: "Doc pages are paused" },
  { name: "docs-make", docId: DP_DOC_V1, list: () => makeableList(), sees: "the version's cap" },
];

for (const scheme of SCHEMES) {
  for (const s of DOCS_STATES) {
    test(`${s.name}, ${scheme}: axe, no sideways scroll, 44 px targets, the picture holds`, async ({ page }, info) => {
      await openDocs(page, s.docId, scheme, { list: s.list() });
      await expect(page.getByText(s.sees).first()).toBeVisible();
      await noSideways(page, s.name);
      await axe(page, `${s.name} ${scheme}`);
      if (info.project.name === "phone") await tapSized(page, s.name);
      await expect(page).toHaveScreenshot(`${s.name}-${scheme}.png`, await fullPageShot(page));
    });
  }
}

test("Open lands on the page through the redirect, and a sibling link stays in the doc", async ({ page, context }) => {
  await openDocs(page, DP_DOC, "light", { list: docList() });
  // the popup has no routes: vite preview proxies it to the stand-in daemon
  // (e2e/docpages-server.mjs), whose 307 and sibling pages are the real shape
  const popupAsked: string[] = [];
  context.on("request", (r) => popupAsked.push(new URL(r.url()).pathname));
  const [popup] = await Promise.all([
    page.waitForEvent("popup"),
    page.getByRole("link", { name: "Open the briefing in a new tab" }).click(),
  ]);
  await popup.waitForLoadState();
  expect(new URL(popup.url()).pathname).toBe("/api/doc-pages/dp_000000000b21/briefing.html");
  expect(await popup.evaluate(() => document.scripts.length)).toBe(0);
  // R37: the page's own footer says how to share it, as plain text
  await expect(popup.getByText("To share: ask Claude Code to publish page", { exact: false }).first()).toBeVisible();
  await popup.locator('a[href="spec.html"]').first().click();
  await popup.waitForURL("**/api/doc-pages/dp_000000000b21/spec.html");
  await expect(popup.locator("#tab-overview")).toBeVisible();
  expect(popupAsked.filter((p) => p.startsWith("/api/doc-pages/dp_000000000b21"))).toEqual([
    "/api/doc-pages/dp_000000000b21",
    "/api/doc-pages/dp_000000000b21/briefing.html",
    "/api/doc-pages/dp_000000000b21/spec.html",
  ]);
});

test("Make pages posts the version's parts", async ({ page }) => {
  const made: string[] = [];
  await openDocs(page, DP_DOC_V1, "light", { list: makeableList(), made });
  await page.getByRole("button", { name: "Make pages" }).click();
  await expect.poll(() => made.length).toBe(1);
  expect(JSON.parse(made[0]!)).toEqual({ source_kind: "plan", source_id: "t_docs", version: "20261112T090000Z" });
});

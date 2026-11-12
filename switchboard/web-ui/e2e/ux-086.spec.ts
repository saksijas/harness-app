import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { fullPageShot } from "./jo-fixtures";
import { HEALTH_FAIL, HEALTH_OK, PERM_Q, PLAN_TASK, RM_Q, openUx } from "./ux-fixtures";
import { needChromium } from "./look";

// 086 T9: the 086 look in a real browser: the plan gate, the permission
// prompt, Changes, the phone tabs and the rail, spend bars, the notification
// monitor and the 086 gallery, light and dark, at 390 px and 1280 px (the
// config's two projects). Fixtures, a frozen clock, no daemon. Baselines:
// e2e/__screenshots__/086/ (macOS Chromium, as 083's).
//
// Ways it can fail, written first:
// 1. a page scrolls sideways (a long path, a diff line, the spend bars);
// 2. a new text or fill pair falls under AA (4.5:1 text, 3:1 bar fills), or
//    axe finds a violation;
// 3. a tab, a rail place or a new button is smaller than 44 x 44;
// 4. Approve is armed before the end of the plan was on screen, or never arms;
// 5. the plan gate bar sits under the phone's tab bar, or covers the plan's
//    last line (also when Core's refusal wraps above the buttons);
// 6. "More options" is open by default, or "Always allow" is reachable while
//    it is closed; a destructive prompt offers it at all;
// 7. Changes is split on a phone or unified by default on a desktop, or the
//    flagged file has no "Outside the plan" badge;
// 8. the monitor's banner shows while the health is ok, or hides on fail;
// 9. the picture changes (one baseline per state, theme and width).

needChromium();

const SCHEMES = ["light", "dark"] as const;

async function settled(page: Page, text: string | RegExp): Promise<void> {
  await expect(page.getByText(text).first()).toBeVisible();
  await expect(page.locator("[aria-busy=true], .skeleton")).toHaveCount(0);
  await page.evaluate(() => document.fonts.ready);
}

async function noSideways(page: Page, what: string): Promise<void> {
  const over = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(over, `${what}: scrolls sideways by ${over}px`).toBeLessThanOrEqual(0);
}

async function axe(page: Page, what: string): Promise<void> {
  const { violations } = await new AxeBuilder({ page }).analyze();
  expect(violations.map((v) => `${v.id} (${v.impact}): ${v.nodes.map((n) => n.target.join(" ")).slice(0, 4).join(" | ")}`), `${what}: axe`).toEqual([]);
}

/** Every visible box matched by `boxes` is at least 44 x 44 (--tap). Buttons
 * are touch targets on the phone (DESIGN, principle 5); tabs and rail places
 * are checked on both projects. */
async function tapSized(boxes: Locator, what: string): Promise<void> {
  const sizes = await boxes.evaluateAll((els) =>
    els
      .map((e) => ({ name: (e.getAttribute("aria-label") ?? e.textContent ?? "").trim(), r: e.getBoundingClientRect() }))
      .filter((x) => x.r.width > 0 && x.r.height > 0)
      .map((x) => ({ name: x.name, w: Math.round(x.r.width), h: Math.round(x.r.height) })),
  );
  expect(sizes.length, `${what}: none shown`).toBeGreaterThan(0);
  for (const s of sizes) expect(s.w >= 44 && s.h >= 44, `${what}: "${s.name}" is ${s.w} x ${s.h}`).toBe(true);
}

// --- 2. contrast of the pairs 086 adds, painted (color-mix and all) and read back
const TEXT_PAIRS: [string, string][] = [
  ["--text", "--success-surface"], // an added diff line
  ["--text", "--danger-surface"], // a removed diff line, the Destructive badge
  ["--text", "--attention-surface"], // "Outside the plan", the banner
  ["--text-2", "--surface-2"], // a hunk header, a spend label
  ["--text-3", "--bg"], // "Some usage has no price", "no cap"
  ["--on-danger", "--danger"], // a destructive Allow once
  ["--on-accent", "--accent"], // Approve
];
const FILL_PAIRS: [string, string][] = [
  ["--text-3", "--surface-2"], // a spend fill below 80 %
  ["--attention", "--surface-2"], // near cap
  ["--danger", "--surface-2"], // over cap
];

async function contrast(page: Page, pairs: [string, string][]): Promise<{ pair: string; ratio: number }[]> {
  return page.evaluate((list) => {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 1;
    const ctx = canvas.getContext("2d", { willReadFrequently: true })!;
    const probe = document.createElement("span");
    document.body.append(probe);
    const rgb = (token: string) => {
      probe.style.color = `var(${token})`;
      ctx.clearRect(0, 0, 1, 1);
      ctx.fillStyle = getComputedStyle(document.body).backgroundColor;
      ctx.fillRect(0, 0, 1, 1);
      ctx.fillStyle = getComputedStyle(probe).color;
      ctx.fillRect(0, 0, 1, 1);
      return [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3);
    };
    const lum = (c: number[]) =>
      c.map((v) => v / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)).reduce((a, v, i) => a + v * [0.2126, 0.7152, 0.0722][i]!, 0);
    const out = list.map(([fg, bg]) => {
      const [a, b] = [lum(rgb(fg)), lum(rgb(bg))].sort((x, y) => y - x);
      return { pair: `${fg} on ${bg}`, ratio: (a! + 0.05) / (b! + 0.05) };
    });
    probe.remove();
    return out;
  }, pairs);
}

for (const scheme of SCHEMES) {
  test(`the new pairs pass AA, ${scheme}`, async ({ page }) => {
    await openUx(page, "/_dev/gallery?set=086", scheme);
    await settled(page, "Gallery: 086");
    for (const r of await contrast(page, TEXT_PAIRS)) expect(r.ratio, `${scheme}: ${r.pair}`).toBeGreaterThanOrEqual(4.5);
    for (const r of await contrast(page, FILL_PAIRS)) expect(r.ratio, `${scheme}: ${r.pair}`).toBeGreaterThanOrEqual(3);
  });
}

// --- §1 the plan gate
const bar = (page: Page) => page.getByRole("group", { name: "Plan decision" });

/** 5. at the bottom of the page the plan's last line is above the bar, and the bar is above the tab bar. */
async function nothingHidden(page: Page, what: string): Promise<void> {
  // the room under the plan follows the bar's height (a ResizeObserver, so a
  // frame later): wait until it has, then scroll, so the shot is the same twice
  await expect
    .poll(() =>
      page.evaluate(() => {
        const bar = document.querySelector("[data-testid=sticky-bar]")!.getBoundingClientRect().height;
        const room = Number.parseFloat(getComputedStyle(document.querySelector(".plan-page")!).paddingBottom);
        return room - Math.ceil(bar);
      }),
    )
    .toBe(0);
  await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
  await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done))));
  const r = await page.evaluate(() => {
    const last = [...document.querySelectorAll(".markdown > *")].at(-1)!.getBoundingClientRect();
    const b = document.querySelector("[data-testid=sticky-bar]")!.getBoundingClientRect();
    const tabs = document.querySelector(".tabbar")?.getBoundingClientRect() ?? null;
    return { last: last.bottom, barTop: b.top, barBottom: b.bottom, tabsTop: tabs && tabs.height > 0 ? tabs.top : null };
  });
  expect(r.last, `${what}: the plan's last line (bottom ${r.last}) is under the bar (top ${r.barTop})`).toBeLessThanOrEqual(r.barTop);
  if (r.tabsTop !== null) expect(r.barBottom, `${what}: the bar sits under the tab bar`).toBeLessThanOrEqual(r.tabsTop + 1);
}

for (const scheme of SCHEMES) {
  test(`plan gate, ${scheme}: Approve arms after the end, nothing hidden, the sheet`, async ({ page }) => {
    await openUx(page, `/tasks/${PLAN_TASK}/plan`, scheme);
    await settled(page, "Plan v2");
    await noSideways(page, "plan");
    const approve = bar(page).getByRole("button", { name: /approve/i });
    await expect(approve).toBeDisabled();
    await expect(approve).toHaveText("Read to the end to approve");
    await expect(bar(page).getByRole("button", { name: "Request changes" })).toBeEnabled();
    if (test.info().project.name === "phone") await tapSized(bar(page).getByRole("button"), "plan gate bar");
    await axe(page, `plan before ${scheme}`);
    await expect(page).toHaveScreenshot(`plan-gate-before-${scheme}.png`, { mask: [page.locator(".conn-dot")] });

    await page.getByTestId("plan-end").scrollIntoViewIfNeeded();
    await expect(bar(page).getByRole("button", { name: "Approve", exact: true })).toBeEnabled();
    await nothingHidden(page, "plan");
    await expect(page).toHaveScreenshot(`plan-gate-after-${scheme}.png`, { mask: [page.locator(".conn-dot")] });

    await bar(page).getByRole("button", { name: "Request changes" }).click();
    const sheet = page.getByRole("dialog", { name: "Request changes" });
    await expect(sheet).toBeVisible();
    await expect(sheet.getByRole("button", { name: "Send" })).toBeDisabled();
    await axe(page, `plan sheet ${scheme}`);
    await expect(page).toHaveScreenshot(`plan-gate-sheet-${scheme}.png`, { mask: [page.locator(".conn-dot")] });
  });
}

test("plan gate: Core's refusal wraps above the buttons and the last line stays above the bar", async ({ page }) => {
  await openUx(page, `/tasks/${PLAN_TASK}/plan`, "light", { health: HEALTH_OK, answerStatus: 409 });
  await settled(page, "Plan v2");
  await page.getByTestId("plan-end").scrollIntoViewIfNeeded();
  await bar(page).getByRole("button", { name: "Approve", exact: true }).click();
  await expect(bar(page).getByRole("alert")).toHaveText("This plan was already answered. Showing its state now.");
  await nothingHidden(page, "plan with the refusal");
  await expect(page).toHaveScreenshot("plan-gate-refused-light.png", { mask: [page.locator(".conn-dot")] });
});

// --- §2 the permission prompt
for (const scheme of SCHEMES) {
  test(`permission prompt, ${scheme}: closed, opened, destructive`, async ({ page }) => {
    await openUx(page, `/questions/${PERM_Q}`, scheme);
    await settled(page, "$ git push --force-with-lease origin sb/t_build");
    await noSideways(page, "prompt");
    const names = await page.locator(".permission-actions button").evaluateAll((els) =>
      els.map((e) => {
        const copy = e.cloneNode(true) as Element;
        copy.querySelectorAll(".keycap").forEach((k) => k.remove()); // the a/d keycaps are aria-hidden
        return (copy.textContent ?? "").trim();
      }),
    );
    expect(names).toEqual(["Deny", "Allow once", "More options"]); // Deny first; Always is not there
    const more = page.getByRole("button", { name: "More options" });
    await expect(more).toHaveAttribute("aria-expanded", "false"); // 6. closed by default
    await expect(page.getByRole("button", { name: "Always allow" })).toHaveCount(0);
    if (test.info().project.name === "phone") await tapSized(page.locator(".permission-actions button"), "prompt buttons");
    await axe(page, `prompt closed ${scheme}`);
    await expect(page).toHaveScreenshot(`permission-closed-${scheme}.png`, { mask: [page.locator(".conn-dot")] });

    await more.click();
    await expect(more).toHaveAttribute("aria-expanded", "true");
    const panel = page.getByRole("group", { name: "More options" });
    await expect(panel.getByText("Always allow running commands for Builder on app")).toBeVisible();
    await expect(panel.getByText("Revoke it in Settings › Repositories")).toBeVisible();
    await expect(panel.getByRole("button", { name: "Always allow" })).toBeVisible();
    await axe(page, `prompt opened ${scheme}`);
    await expect(page).toHaveScreenshot(`permission-opened-${scheme}.png`, { mask: [page.locator(".conn-dot")] });

    await openUx(page, `/questions/${RM_Q}`, scheme);
    await settled(page, "$ rm -rf build/");
    await expect(page.getByText("Destructive", { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "More options" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Allow once" })).toHaveAttribute("data-variant", "danger");
    await axe(page, `prompt destructive ${scheme}`);
    await expect(page).toHaveScreenshot(`permission-destructive-${scheme}.png`, { mask: [page.locator(".conn-dot")] });
  });
}

// --- §3 Changes
for (const scheme of SCHEMES) {
  test(`changes, ${scheme}: unified on a phone, split on a desktop, one file outside the plan`, async ({ page }, info) => {
    await openUx(page, "/tasks/t_build/changes", scheme);
    await settled(page, "src/billing/invoice.ts");
    await expect(page.getByTestId("changes-summary")).toHaveText("5 files · 1 file outside the plan");
    await expect(page.getByText("Outside the plan", { exact: true })).toHaveCount(1);
    await page.getByRole("button", { name: /src\/billing\/invoice\.ts/ }).click();
    const diff = page.getByRole("region", { name: "Diff of src/billing/invoice.ts" });
    await expect(diff).toBeVisible();
    await expect(diff).toHaveAttribute("data-mode", info.project.name === "phone" ? "unified" : "split");
    if (info.project.name === "desktop") await expect(page.getByRole("button", { name: "Split" })).toHaveAttribute("aria-pressed", "true");
    else await expect(page.getByRole("button", { name: "Split" })).toHaveCount(0);
    await noSideways(page, "changes");
    const inside = await diff.evaluate((el) => el.scrollWidth > el.clientWidth);
    expect(inside, "the long diff line scrolls inside the diff").toBe(true);
    await axe(page, `changes ${scheme}`);
    await expect(page).toHaveScreenshot(`changes-${scheme}.png`, await fullPageShot(page));
  });
}

// --- §4 the phone's tabs and the desktop rail
for (const scheme of SCHEMES) {
  test(`nav, ${scheme}: five tabs or the rail, each at least 44 x 44`, async ({ page }, info) => {
    await openUx(page, "/", scheme);
    await settled(page, "Rate limit the API");
    await noSideways(page, "home");
    if (info.project.name === "phone") {
      const tabs = page.locator(".tabbar nav > a, .tabbar nav > button");
      expect((await tabs.allInnerTexts()).map((t) => t.replace(/\d+/g, "").trim())).toEqual(["Inbox", "Runs", "New", "Activity", "More"]);
      await tapSized(tabs, "phone tabs");
      await expect(page.locator(".tabbar nav [aria-current=page]")).toHaveCount(1);
      await expect(page.locator(".tabbar")).toHaveScreenshot(`nav-tabs-${scheme}.png`);
      await page.locator(".tabbar").getByRole("button", { name: "More" }).click();
      const sheet = page.getByRole("dialog");
      await expect(sheet.getByRole("link", { name: "Chat" })).toBeVisible();
      await expect(sheet.getByRole("link", { name: "Settings" })).toBeVisible();
      await tapSized(sheet.getByRole("link"), "More sheet");
      await axe(page, `more sheet ${scheme}`);
      await expect(page).toHaveScreenshot(`nav-more-${scheme}.png`, { mask: [page.locator(".conn-dot")] });
    } else {
      const rail = page.locator(".nav-rail nav a");
      expect((await rail.allInnerTexts()).map((t) => t.replace(/\d+/g, "").trim())).toEqual(["Inbox", "Runs", "Activity", "Chat", "Jam", "Settings"]);
      await tapSized(rail, "rail");
      await expect(page.locator(".nav-rail [aria-current=page]")).toHaveCount(1);
      await axe(page, `rail ${scheme}`);
      await expect(page.locator(".nav-rail")).toHaveScreenshot(`nav-rail-${scheme}.png`);
    }
  });
}

// --- §6 spend bars on Home's Spend card
for (const scheme of SCHEMES) {
  test(`spend card, ${scheme}: near the daily cap, over the weekly one`, async ({ page }) => {
    await openUx(page, "/", scheme);
    await settled(page, "Rate limit the API");
    const meters = page.getByRole("meter");
    await expect(meters).toHaveCount(2);
    await expect(page.getByText("Near cap", { exact: true })).toBeVisible();
    await expect(page.getByText("Over cap", { exact: true })).toBeVisible();
    await noSideways(page, "home with spend bars");
    const card = page.locator(".ui-spend").first().locator("xpath=ancestor::section[1]");
    await expect(card).toHaveScreenshot(`spend-card-${scheme}.png`);
  });
}

// --- §7 the monitor: the banner and the Telegram panel
for (const scheme of SCHEMES) {
  test(`notifications, ${scheme}: ok has no banner; fail shows it and the panel says why`, async ({ page }) => {
    await openUx(page, "/settings/integrations", scheme, { health: HEALTH_OK, answerStatus: 200 });
    await settled(page, "Telegram sends go out");
    await expect(page.locator(".notify-banner")).toHaveCount(0);
    const panel = page.locator(".notify-health");
    await expect(page.getByRole("button", { name: "Send a test" })).toBeVisible();
    if (test.info().project.name === "phone") await tapSized(page.getByRole("button", { name: "Send a test" }), "Send a test");
    await noSideways(page, "integrations");
    await axe(page, `integrations ok ${scheme}`);
    await expect(panel).toHaveScreenshot(`notify-panel-ok-${scheme}.png`);

    await openUx(page, "/settings/integrations", scheme, { health: HEALTH_FAIL, answerStatus: 200 });
    await settled(page, "Telegram replies are not being read (last read 4 min ago)");
    const banner = page.locator(".notify-banner");
    await expect(banner).toContainText("Notifications are not going out: Telegram replies are not being read (last read 4 min ago).");
    await expect(banner.getByRole("link", { name: "Check them" })).toHaveAttribute("href", "/app/settings/integrations");
    await noSideways(page, "integrations with the banner");
    await axe(page, `integrations fail ${scheme}`);
    await expect(banner).toHaveScreenshot(`notify-banner-${scheme}.png`);
    await expect(panel).toHaveScreenshot(`notify-panel-fail-${scheme}.png`);
  });
}

// --- the 086 gallery (PlanGateBar, PermissionPrompt, DiffView, SpendBar, NotifyBanner)
for (const scheme of SCHEMES) {
  test(`gallery 086, ${scheme}: axe, no sideways scroll, and the picture holds`, async ({ page }) => {
    await openUx(page, "/_dev/gallery?set=086", scheme);
    await settled(page, "Gallery: 086");
    await page.getByTestId("g-perm-open").getByRole("button", { name: "More options" }).click();
    await expect(page.getByTestId("g-perm-open").getByRole("button", { name: "Always allow" })).toBeVisible();
    await expect(page.locator(".gallery .sticky-bar").first().getByRole("button", { name: /approve/i })).toBeDisabled();
    await expect(page.locator(".gallery .sticky-bar").nth(1).getByRole("button", { name: "Approve", exact: true })).toBeEnabled();
    await expect(page.getByRole("meter")).toHaveCount(5);
    await noSideways(page, "gallery 086");
    await axe(page, `gallery 086 ${scheme}`);
    await expect(page).toHaveScreenshot(`gallery-086-${scheme}.png`, await fullPageShot(page));
  });
}

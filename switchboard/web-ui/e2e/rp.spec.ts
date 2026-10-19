import { existsSync } from "node:fs";
import { type APIRequestContext, type Locator, type Page, chromium, expect, test } from "@playwright/test";

// repolish Tasks 12 and 26: the repolished dashboard at phone (390x844) and
// desktop (1280x800) width against the real daemon (tests/e2e/rp_server.py
// on the repolish E2E world). One world serves both projects; the browser's
// clock is fixed at the world's scripted clock, so every "N min ago" and
// snooze time is the same on every run.
//
// Ways it can fail, written first:
// 1. a route renders "Not found." or the wrong tab is active (cold deep links
//    /app/tasks/new, /app/questions, /app/chat, /app/personas,
//    /app/questions/<id>);
// 2. a visible interactive element under 44x44, or horizontal scroll at 390px;
// 3. agent text becomes HTML (the canary <img src=x> exists anywhere);
// 4. the run page loses the story: no status sentence, no plan, a group that
//    does not expand, the raw switch not swapping; the raw log shows a secret
//    instead of GITHUB_TOKEN=***;
// 5. the tab bar covers the composer;
// 6. the Inbox scrolls sideways while a row is swiped; a snooze shows a toast
//    but the row stays; Undo does not bring it back;
// 7. a notice canary or a crew note creates an element; a crew note over 60
//    characters; the crew panel forgets it was collapsed;
// 8. the palette lists a stop/pause/grant command; a Settings page on a phone
//    without a way back.
// Facts go to tests/e2e/artifacts/rp_browser.e2e.json through the server
// (one entry per test and project); screenshots to
// screenshots/rp/{project}-{page}.png for the operator's review.

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

// screenshots live outside test-results/ (other flows wipe it): kept for the operator
const SHOTS = "screenshots/rp";
const SECRET = "ghp_abcdefghijklmnopqrstuvwxyz0123";
const SETTINGS = ["general", "repositories", "agents", "accounts", "integrations", "advanced"]; // P2e Task 9
const FORBIDDEN = /stop|pause|grant|allow|deny/i;
// An item names a place, an agent or an inbox item ("Builder stopped after an
// error" is an item's title); a command starts with its verb.
// P2e Task 8/10: "Stop watching #n" is in Actions on purpose: it waits out an Undo toast
const UNDOABLE = /^\s*Stop watching #\d+/;
const COMMAND = /^\s*(stop|pause|grant|allow|deny)\b/i;

type Steps = Record<string, unknown>[];

async function control(request: APIRequestContext, path: string, data?: unknown) {
  const response = data === undefined ? await request.post(path) : await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()} ${await response.text()}`).toBeTruthy();
  return response.json();
}

/** Visible interactive elements under 44x44 CSS px, by name. An empty list
 * is the pass. What counts (fix round 1): links, buttons, fields, summaries,
 * labels holding a control, and the roles button, switch, option (cmdk items),
 * menuitem, tab, link, checkbox and radio. A checkbox or radio inside a label
 * is measured by its label (the label is what a finger taps). Skipped: what
 * is not rendered at all (no client rects: display none, a closed details),
 * `visibility: hidden`, and the page behind an open modal (aria-hidden or
 * inert while a dialog is open). A rendered control with a name at 0x0 is a
 * failure ("zero-size"), never skipped. */
async function tapTargets(page: Page): Promise<string[]> {
  return page.evaluate(() => {
    const bad: string[] = [];
    // P2e Task 1: 44px is a touch rule. With a mouse the floor is WCAG 2.2's 24px
    // for controls (inline links in text are exempt).
    const coarse = matchMedia("(pointer: coarse)").matches;
    const floor = coarse ? 44 : 24;
    const selector = [
      "a", "button", "input", "select", "textarea", "summary",
      "label:has(input, select, textarea)",
      "[role=button]", "[role=switch]", "[role=option]", "[cmdk-item]", "[role=menuitem]",
      "[role=tab]", "[role=link]", "[role=checkbox]", "[role=radio]",
    ].join(", ");
    const modal = document.querySelector("[role=dialog], [role=alertdialog]") !== null;
    for (const el of document.querySelectorAll<HTMLElement>(selector)) {
      if (el instanceof HTMLInputElement && el.type === "hidden") continue;
      if (el.getClientRects().length === 0) continue; // not rendered
      const style = getComputedStyle(el);
      if (style.visibility === "hidden") continue;
      if (modal && el.closest("[aria-hidden=true], [inert]")) continue;
      const input = el instanceof HTMLInputElement && (el.type === "checkbox" || el.type === "radio");
      const target = (input && el.closest("label")) || el;
      const r = target.getBoundingClientRect();
      const name = (el.getAttribute("aria-label") ?? target.textContent ?? "").trim().replace(/\s+/g, " ");
      if (r.width === 0 || r.height === 0) {
        if (name || el.matches("input, select, textarea")) bad.push(`zero-size ${el.tagName.toLowerCase()}:${name.slice(0, 30)}`);
        continue;
      }
      if (!coarse && el.matches("a, [role=link]")) continue;
      if (r.width < floor || r.height < floor) {
        bad.push(`${el.tagName.toLowerCase()}:${name.slice(0, 30)} ${Math.round(r.width)}x${Math.round(r.height)}`);
      }
    }
    return bad;
  });
}

async function noHScroll(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
}

const canaries = (page: Page) => page.evaluate(() => document.querySelectorAll("img[src=x]").length);

const mainLink = (page: Page, tab: string) =>
  page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: new RegExp(`^${tab}`) });

/** Scrolled to the very bottom: the top of the phone's tab bar minus the
 * bottom of `el` (>= 0: the tab bar never covers it). */
async function clearOfTabBar(page: Page, el: Locator): Promise<number> {
  await page.evaluate(() => {
    window.scrollTo(0, document.documentElement.scrollHeight);
    for (const n of document.querySelectorAll<HTMLElement>("*")) {
      if (n.scrollHeight > n.clientHeight && /auto|scroll/.test(getComputedStyle(n).overflowY)) n.scrollTop = n.scrollHeight;
    }
  });
  const box = await el.boundingBox();
  const bar = await page.locator("footer.tabbar").boundingBox();
  expect(box).not.toBeNull();
  expect(bar).not.toBeNull();
  return Math.round(bar!.y - (box!.y + box!.height));
}

/** repolish C33 (fix round 1: every *TapFailures key): every recorded
 * tap-target list, flattened (must be empty). */
function allTapFailures(steps: Steps): string[] {
  const out: string[] = [];
  const add = (where: string, v: unknown) => {
    if (Array.isArray(v)) out.push(...v.map((x) => `${where}: ${String(x)}`));
    else if (v && typeof v === "object") for (const [k, x] of Object.entries(v)) add(`${where}/${k}`, x);
  };
  const walk = (where: string, o: Record<string, unknown>) => {
    for (const [k, v] of Object.entries(o)) {
      if (/tapFailures$/i.test(k)) add(`${where} ${k}`, v);
      else if (v && typeof v === "object" && !Array.isArray(v)) walk(`${where} ${k}`, v as Record<string, unknown>);
    }
  };
  for (const s of steps) walk(String(s.step), s);
  return out;
}

/** fix round 1: the facts that must hold, asserted directly (update mode
 * rewrites the artifact; it never makes a regression pass). */
function assertFlow(steps: Steps) {
  expect(allTapFailures(steps)).toEqual([]);
  for (const s of steps) {
    if ("canaryElements" in s) expect(s.canaryElements, `${String(s.step)} canary`).toBe(0);
    for (const k of ["composerClearOfTabBar", "lastRowClearOfTabBar"]) {
      if (k in s && s[k] !== null) expect(s[k], `${String(s.step)} ${k}`).toBe(true);
    }
    if ("swipeScrolledSideways" in s && s.swipeScrolledSideways !== null) expect(s.swipeScrolledSideways).toBe(false);
  }
}

async function finish(request: APIRequestContext, project: string, suite: string, steps: Steps) {
  const { match, rendered } = await control(request, "/_test/finish", { project, suite, steps });
  expect(match, rendered).toBe(true);
}

test("repolish shell and run story", async ({ page, request }, info) => {
  const project = info.project.name;
  const phone = project === "phone";
  const steps: Steps = [];
  const record = (step: string, facts: Record<string, unknown> = {}) => steps.push({ step, ...facts });
  const { run_id, secret_run_id, now } = await control(request, "/_test/scripted_build");
  const { question_id } = await control(request, "/_test/inbox_world");
  await page.clock.setFixedTime(new Date(now));

  // 1. four places, each with its own tab active, no sideways scroll
  for (const [path, tab] of [
    // P2e Task 5: Home · Tasks · Chat · Settings
    ["/app/", "Home"],
    ["/app/tasks", "Tasks"],
    ["/app/chat", "Chat"],
    ["/app/settings", "Settings"],
  ] as const) {
    await page.goto(path);
    await expect(mainLink(page, tab)).toHaveAttribute("aria-current", "page");
    await expect(page.getByText("Not found.")).toHaveCount(0);
    await noHScroll(page);
    record("page", {
      project,
      path,
      tapFailures: await tapTargets(page),
      canaryElements: await canaries(page),
      // the toaster's region while no toast shows: it should take no room
      emptyToasterWidth: await page
        .locator('section[aria-label^="Notifications"]')
        .evaluate((e) => (e.childElementCount ? null : Math.round(e.getBoundingClientRect().width))),
    });
    await page.screenshot({ path: `${SHOTS}/${project}-${tab.toLowerCase()}.png`, fullPage: true });
  }

  // cold deep links: the old names redirect, a question opens under Inbox
  for (const [from, to] of [
    ["/app/inbox", "/app/"], // P2e Task 5
    ["/app/questions", "/app/"],
    ["/app/personas", "/app/settings/agents"],
  ] as const) {
    await page.goto(from);
    await expect(page).toHaveURL(new RegExp(`${to.replace(/\/$/, "")}/?$`));
    record("redirect", { from, to });
  }
  await page.goto(`/app/questions/${question_id}`);
  await expect(mainLink(page, "Home")).toHaveAttribute("aria-current", "page"); // P2e Task 5
  await expect(page.getByText("Not found.")).toHaveCount(0);
  record("question deep link", { project, path: `/app/questions/${question_id}`, tab: "Home" });

  // the New task sheet opens cold over the chat; Escape goes back to /
  await page.goto("/app/tasks/new");
  const sheet = page.getByRole("dialog", { name: "New task" });
  await expect(sheet).toBeVisible();
  // vaul slides the sheet in: wait until no finite animation runs or is
  // pending (spinners loop forever) and the sheet holds still across two
  // animation frames, on two polls in a row; then measure
  let still = 0;
  await expect
    .poll(async () => {
      const ok = await sheet.evaluate(
        (el) =>
          new Promise<boolean>((resolve) => {
            const busy = () =>
              document
                .getAnimations()
                .some((a) => (a.playState === "running" || a.pending) && a.effect?.getTiming().iterations !== Infinity) ||
              el.getAnimations({ subtree: true }).some((a) => a.playState !== "finished" && a.effect?.getTiming().iterations !== Infinity);
            const y0 = el.getBoundingClientRect().y;
            // rAF can stall on a busy or occluded browser; an evaluate that
            // never returns would outlive the poll's timeout, so give up on
            // this sample after 1 s and let the poll try again (or fail)
            const giveUp = setTimeout(() => resolve(false), 1000);
            requestAnimationFrame(() =>
              requestAnimationFrame(() => {
                clearTimeout(giveUp);
                resolve(!busy() && el.getBoundingClientRect().y === y0);
              }),
            );
          }),
      );
      still = ok ? still + 1 : 0;
      return still;
    }, { timeout: 15_000, intervals: [100, 200, 500] })
    .toBeGreaterThanOrEqual(2);
  const sheetBox = await sheet.boundingBox();
  await page.screenshot({ path: `${SHOTS}/${project}-new-task.png` });
  const sheetTaps = await tapTargets(page);
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(/\/app\/?$/);
  await expect(mainLink(page, "Home")).toHaveAttribute("aria-current", "page"); // P2e Task 5: the sheet opens over Home
  record("sheet", {
    project,
    coldOpen: true,
    // vaul: full height on phones, a right-hand panel on desktop
    box: {
      top: Math.round(sheetBox!.y),
      height: Math.round(sheetBox!.height),
      left: Math.round(sheetBox!.x),
      width: Math.round(sheetBox!.width),
    },
    tapFailures: sheetTaps,
  });

  // 2. the run page tells the story
  await page.goto(`/app/runs/${run_id}`);
  const h1 = page.getByRole("heading", { level: 1 });
  await expect(h1).toBeVisible();
  await expect(mainLink(page, "Tasks")).toHaveAttribute("aria-current", "page"); // P2e Task 5
  const plan = page.getByRole("list", { name: "Plan" });
  await expect(plan).toBeVisible();
  const group = page.locator(".tl-group button").first();
  await group.click();
  await expect(group).toHaveAttribute("aria-expanded", "true");
  await noHScroll(page);
  const files = page.locator(".run-result");
  await expect(files).toContainText("files changed");
  record("run", {
    project,
    sentence: await h1.textContent(),
    plan: await plan.getByRole("listitem").allTextContents(),
    group: await group.textContent(),
    groups: await page.locator(".tl-group > button").allTextContents(),
    narration: await page.locator(".tl-narration strong").allTextContents(),
    canaryElements: await canaries(page),
    tapFailures: await tapTargets(page),
    files: (await files.locator("p, summary").allTextContents()).map((t) => t.trim()),
    composerClearOfTabBar: phone ? (await clearOfTabBar(page, page.locator(".run-composer"))) >= 0 : null,
    lastRowClearOfTabBar: phone ? (await clearOfTabBar(page, page.locator(".run-hint"))) >= 0 : null,
  });
  await page.screenshot({ path: `${SHOTS}/${project}-run.png`, fullPage: true });
  await page.locator("details.run-details > summary").click();
  await expect(page.locator("details.run-details")).toHaveAttribute("open", "");
  const detailsTaps = await tapTargets(page);
  await page.screenshot({ path: `${SHOTS}/${project}-run-details.png`, fullPage: true });
  await page.getByRole("switch", { name: "Show raw log" }).check();
  await expect(page.locator(".raw-log li").first()).toBeVisible();
  await expect(page.locator(".tl-list")).toHaveCount(0);
  // repolish C33: the switch keeps its natural size; the label is the 44px hit area
  const switchBox = (await page.getByRole("switch", { name: "Show raw log" }).boundingBox())!;
  record("raw", {
    project,
    // fix round 1: measured with Details open and the raw log shown
    detailsTapFailures: detailsTaps,
    tapFailures: await tapTargets(page),
    rows: await page.locator(".raw-log li").count(),
    switchSize: [Math.round(switchBox.width), Math.round(switchBox.height)],
  });
  expect(Math.max(switchBox.width, switchBox.height)).toBeLessThanOrEqual(24);

  // the redaction check m2b lost: the raw log shows GITHUB_TOKEN=***, never the secret
  await page.goto(`/app/runs/${secret_run_id}`);
  await page.getByRole("switch", { name: "Show raw log" }).check();
  const raw = page.locator(".raw-log");
  await expect(raw).toContainText("GITHUB_TOKEN=***");
  const rawText = (await raw.textContent()) ?? "";
  const pageHasSecret = (await page.content()).includes(SECRET);
  expect(rawText).not.toContain(SECRET);
  expect(pageHasSecret).toBe(false);
  await page.getByRole("switch", { name: "Show raw log" }).uncheck();
  await expect(page.getByRole("list", { name: "Activity" })).toContainText("Ran the tests");
  record("redaction", {
    project,
    rawShowsRedacted: rawText.includes("GITHUB_TOKEN=***"),
    rawShowsSecret: rawText.includes(SECRET),
    pageShowsSecret: pageHasSecret || (await page.content()).includes(SECRET),
  });

  await finish(request, project, "shell", steps);
  // repolish C33: every visible control is at least 44x44; the empty toaster takes no room
  assertFlow(steps);
  for (const s of steps.filter((x) => x.step === "page")) expect(s.emptyToasterWidth).toBe(0);
});

test("repolish phases 2-5", async ({ page, request }, info) => {
  const project = info.project.name;
  const phone = project === "phone";
  const steps: Steps = [];
  const record = (step: string, facts: Record<string, unknown> = {}) => steps.push({ step, ...facts });
  const world = await control(request, "/_test/inbox_world");
  await page.clock.setFixedTime(new Date(world.now));

  // --- Inbox: sections, snooze by swipe (phone) or J then H (desktop), Undo
  await page.goto("/app/inbox");
  const needsYou = page.getByRole("region", { name: "Needs you" });
  const row = needsYou.getByRole("listitem").filter({ hasText: world.question_title });
  await expect(row).toHaveCount(1);
  const sections = await page.locator("main section[aria-label] h2").allTextContents(); // P2e Task 5: Home's sections
  const rows = await page.locator(".inbox-row .inbox-title, .decision-row .action-title").allTextContents(); // P2e Task 5
  // repolish C33: a title is never cut (it wraps); the detail line may ellipsize
  const cutTitles = await page
    .locator(".inbox-row .inbox-title strong, .decision-row .action-title") // P2e Task 5
    .evaluateAll((els) => els.filter((e) => e.scrollWidth > e.clientWidth + 1).map((e) => e.textContent ?? ""));
  await noHScroll(page);
  const inboxTaps = await tapTargets(page);
  await page.screenshot({ path: `${SHOTS}/${project}-inbox.png`, fullPage: true });
  let swipeScrolled: boolean | null = null;
  let menuTaps: string[] = [];
  if (phone) {
    // from the row's right half (on its detail line) leftwards.
    // P2e Task 5 fix round 1: the card's swipe left snoozes for an hour at once
    // (its buttons offer the same); the card's buttons are measured instead.
    menuTaps = await tapTargets(page);
    const box = (await row.locator(".inbox-detail").boundingBox())!;
    const x = box.x + box.width - 4;
    const y = box.y + box.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x - 120, y, { steps: 6 });
    swipeScrolled = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
    expect(swipeScrolled).toBe(false);
    await page.mouse.up();
  } else {
    // P2e Task 5 fix round 1: the card's snoozes are buttons on it
    await expect(row.getByRole("button", { name: "Snooze 1 hour" })).toBeVisible();
    menuTaps = await tapTargets(page);
    await page.locator("body").click({ position: { x: 5, y: 5 } });
    await page.keyboard.press("j");
    await page.keyboard.press("j");
    await expect(row).toHaveClass(/selected/);
    await page.keyboard.press("h");
  }
  const toast = page.getByText(/^Snoozed until/);
  await expect(toast).toBeVisible();
  const toastText = await toast.textContent();
  await expect(row).toHaveCount(0);
  if (phone) await page.getByRole("button", { name: "Undo" }).click();
  else await page.keyboard.press("u");
  await expect(row).toHaveCount(1);
  await noHScroll(page);
  // fix round 1: a snooze is the server's, not an optimistic hide: snooze
  // again, reload, the row stays gone; then restore it through the API
  if (phone) {
    await row.getByRole("button", { name: "Snooze 1 hour" }).click(); // P2e Task 5 fix round 1
  } else {
    await page.keyboard.press("j");
    await page.keyboard.press("j");
    await expect(row).toHaveClass(/selected/);
    await page.keyboard.press("h");
  }
  await expect(row).toHaveCount(0);
  await page.reload();
  await expect(needsYou.getByRole("listitem").first()).toBeVisible();
  await expect(row).toHaveCount(0);
  const restored = await request.post(`/api/inbox/items/${world.question_key}/restore`);
  expect(restored.ok(), await restored.text()).toBe(true);
  await page.reload();
  await expect(row).toHaveCount(1);
  record("inbox", {
    project,
    sections,
    rows,
    snoozedBy: phone ? "swipe" : "j j h",
    swipeScrolledSideways: swipeScrolled,
    toast: toastText,
    rowGoneAfterSnooze: true,
    rowBackAfterUndo: true,
    snoozeSurvivesReload: true,
    menuTapFailures: menuTaps,
    cutTitles,
    tapFailures: inboxTaps,
  });

  // --- Chat: the crew, the notice, the delivery and draft cards
  await page.goto("/app/chat"); // P2e Task 5: Chat moved to /chat
  const notice = page.getByRole("note").filter({ hasText: "needs a login" });
  await expect(notice).toBeVisible();
  const delivery = page.getByRole("article", { name: "PR ready" });
  await expect(delivery.getByRole("heading", { name: /^PR ready:/ })).toBeVisible();
  const draft = page.getByRole("article", { name: "Task draft" });
  await expect(draft).toBeVisible();
  const crew = phone
    ? page.getByRole("navigation", { name: "Crew" })
    : page.getByRole("complementary", { name: "Crew" });
  await expect(crew).toBeVisible();
  const notes = await crew.locator(".crew-note").allTextContents();
  // repolish C33: the note follows the status (a run that needs you never says "Working")
  const needsYouNotes = await crew
    .locator("a[aria-label$=', Needs you']")
    .evaluateAll((els) => els.map((e) => e.querySelector(".crew-note")?.textContent ?? ""));
  await noHScroll(page);
  const chatTaps = await tapTargets(page);
  await page.screenshot({ path: `${SHOTS}/${project}-chat-crew.png`, fullPage: true });
  let collapsed: Record<string, unknown> | null = null;
  if (!phone) {
    await crew.getByRole("button", { name: "Collapse" }).click();
    await expect(crew).toHaveAttribute("data-collapsed", "true");
    await page.reload();
    await expect(page.getByRole("complementary", { name: "Crew" })).toHaveAttribute("data-collapsed", "true");
    await page.screenshot({ path: `${SHOTS}/${project}-chat-crew-collapsed.png`, fullPage: true });
    collapsed = { afterReload: true, tapFailures: await tapTargets(page) };
    await page.getByRole("complementary", { name: "Crew" }).getByRole("button", { name: "Expand" }).click();
  }
  record("crew", {
    project,
    notes,
    longestNote: Math.max(...notes.map((n) => n.length)),
    needsYouNotes,
    canaryElements: await canaries(page),
    composerClearOfTabBar: phone ? (await clearOfTabBar(page, page.locator("form.composer"))) >= 0 : null,
    collapsed,
    tapFailures: chatTaps,
  });
  expect(Math.max(...notes.map((n) => n.length))).toBeLessThanOrEqual(60);
  record("cards", {
    project,
    notice: (await notice.locator(".notice-text").textContent()) ?? "",
    delivery: await delivery.getByRole("heading").textContent(),
    deliveryChoices: await delivery.locator(".action-choices button").allTextContents(),
    draft: await draft.getByRole("heading").textContent(),
    draftChoices: await draft.locator(".action-choices button").allTextContents(),
    canaryElements: await canaries(page),
  });

  // --- Settings: six pages behind one tab bar at every width (it scrolls sideways on a phone)
  await page.goto("/app/settings");
  const list = await page.getByRole("navigation", { name: "Settings" }).getByRole("link").allTextContents();
  const tabsUnderlined = await page.locator(".settings-side a, .settings-list a").evaluateAll((els) =>
    els.filter((e) => getComputedStyle(e).textDecorationLine !== "none").length,
  );
  await noHScroll(page);
  const settingsTaps: Record<string, string[]> = { index: await tapTargets(page) };
  await page.screenshot({ path: `${SHOTS}/${project}-settings.png`, fullPage: true });
  const tabBar: Record<string, boolean> = {};
  for (const slug of SETTINGS) {
    await page.goto(`/app/settings/${slug}`);
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    await expect(page.getByText("Not found.")).toHaveCount(0);
    await noHScroll(page);
    // P2e Task 10: a phone shows the back link and no side nav; a desktop the reverse
    const sideNav = await page.getByRole("navigation", { name: "Settings" }).isVisible();
    const backLink = await page.getByRole("link", { name: "‹ Settings" }).isVisible();
    tabBar[slug] = phone ? backLink && !sideNav : sideNav && !backLink;
    settingsTaps[slug] = await tapTargets(page);
    await page.screenshot({ path: `${SHOTS}/${project}-settings-${slug}.png`, fullPage: true });
  }
  // a preset grant on the repo shows a chip with the time left; Ask me first takes it back
  await page.goto("/app/settings/repositories"); // P2e Task 9: presets live with repositories
  const picker = page.getByRole("group", { name: "app", exact: true });
  // the radios are controlled by the server's grants: click, then wait for the state
  const edit = picker.getByRole("radio", { name: /Edit freely in their own copy/ });
  await edit.click();
  await expect(edit).toBeChecked();
  const chip = picker.locator(".grant-chip");
  await expect(chip).toContainText("left");
  const chipText = await chip.locator("span").first().textContent();
  await page.screenshot({ path: `${SHOTS}/${project}-settings-permissions-granted.png`, fullPage: true });
  const ask = picker.getByRole("radio", { name: /Ask me first/ });
  await ask.click();
  await expect(ask).toBeChecked();
  await expect(chip).toHaveCount(0);
  record("settings", { project, pages: list, tabsUnderlined, tabBar, grantChip: chipText, tapFailures: settingsTaps });

  // --- the palette: open, list, jump to the run by its short title
  await page.goto("/app/");
  if (phone) await page.getByRole("button", { name: "Search", exact: true }).click();
  else await page.keyboard.press(process.platform === "darwin" ? "Meta+K" : "Control+K");
  const palette = page.getByRole("dialog", { name: "Command palette" });
  await expect(palette).toBeVisible();
  await expect(palette.locator("[cmdk-item]").first()).toBeVisible();
  const labels = await palette.locator("[cmdk-item]").allTextContents();
  const actions = await palette.locator("[cmdk-group]").filter({ hasText: /^Actions/ }).locator("[cmdk-item]").allTextContents();
  const forbidden = [...labels.filter((l) => COMMAND.test(l) && !UNDOABLE.test(l)), ...actions.filter((l) => FORBIDDEN.test(l) && !UNDOABLE.test(l))];
  await noHScroll(page);
  const paletteTaps = await tapTargets(page);
  await page.screenshot({ path: `${SHOTS}/${project}-palette.png` });
  expect(forbidden).toEqual([]);
  // the one exempt action waits out an Undo toast before it stops anything (P2e Task 10, R11):
  // Undo cancels it on the client, so no stop is sent, and no re-watch is needed
  const sent: string[] = [];
  await page.route(/\/api\/pr-watches\/[^/]+\/(stop|rewatch)$/, (route) => {
    sent.push(new URL(route.request().url()).pathname.split("/").pop() as string);
    return route.fulfill({ json: {} });
  });
  await palette.getByRole("option", { name: /^\s*Stop watching #\d+/ }).click();
  await expect(page.getByRole("button", { name: "Undo" })).toBeVisible();
  expect(sent).toEqual([]); // nothing goes out while the window is open
  await page.getByRole("button", { name: "Undo" }).click();
  await page.waitForTimeout(5500); // past the window: still nothing
  expect(sent).toEqual([]);
  await page.unroute(/\/api\/pr-watches\/[^/]+\/(stop|rewatch)$/);
  if (phone) await page.getByRole("button", { name: "Search", exact: true }).click();
  else await page.keyboard.press(process.platform === "darwin" ? "Meta+K" : "Control+K");
  await expect(palette).toBeVisible();
  await palette.getByRole("combobox").fill(world.short_title ?? "Queue answers 409");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(new RegExp(`/app/runs/${world.run_id}$`));
  record("palette", {
    project,
    labels,
    actions,
    forbidden,
    jumpedTo: new URL(page.url()).pathname,
    tapFailures: paletteTaps,
  });

  // --- the keyboard map on the Inbox
  await page.goto("/app/inbox");
  await expect(page.getByRole("region", { name: "Needs you" })).toBeVisible();
  await page.keyboard.press("?");
  const map = page.getByRole("dialog", { name: "Keyboard shortcuts" });
  await expect(map).toBeVisible();
  const inboxSection = map.locator("section").filter({ has: page.getByRole("heading", { name: "Home" }) }); // P2e Task 5
  const inboxKeys = (await inboxSection.count()) ? await inboxSection.locator("kbd").allTextContents() : [];
  const sectionsShown = await map.getByRole("heading", { level: 3 }).allTextContents();
  await page.screenshot({ path: `${SHOTS}/${project}-keymap.png` });
  // the Inbox's keys are bound on desktop only (a phone has no keyboard)
  if (!phone) for (const k of ["J", "K", "E", "H", "U"]) expect(inboxKeys).toContain(k);
  record("keymap", { project, sections: sectionsShown, inboxKeys, tapFailures: await tapTargets(page) });

  await finish(request, project, "phases", steps);
  // repolish C33: the polish wave's checks
  assertFlow(steps);
  expect(cutTitles).toEqual([]);
  expect(needsYouNotes.length).toBeGreaterThan(0);
  for (const n of needsYouNotes) expect(n).not.toBe("Working");
  expect(tabsUnderlined).toBe(0);
  for (const slug of SETTINGS) expect(tabBar[slug]).toBe(true);
});

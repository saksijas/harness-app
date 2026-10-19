import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, test, type Page } from "@playwright/test";
import { details, openSteps } from "./taskPage"; // P2e Task 4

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
const SEEDED = `test-results/p2e-seed-${process.env.SWITCHBOARD_E2E_P2E_PORT}.json`;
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
    const timeline = await openSteps(page); // P2e Task 4: every step is in Details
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

test("controls: 44px on touch, never under 24px with a mouse", async ({ page, request }, info) => {
  const seeded = await seedDelivery(request);
  const touch = info.project.name === "phone";
  for (const path of ["/app/", "/app/inbox", "/app/agents", "/app/settings", `/app/tasks/${seeded.delivered}`]) {
    await page.goto(path);
    await page.waitForLoadState("networkidle");
    const small = await page.evaluate((floor) => {
      const bad: string[] = [];
      const sel = "button, input:not([type=checkbox]):not([type=radio]):not([type=hidden]), select, textarea";
      for (const el of document.querySelectorAll<HTMLElement>(sel)) {
        if (el.getClientRects().length === 0 || getComputedStyle(el).visibility === "hidden") continue;
        const r = el.getBoundingClientRect();
        if (r.height === 0) continue;
        if (r.height < floor) bad.push(`${el.tagName.toLowerCase()}:${(el.getAttribute("aria-label") ?? el.textContent ?? "").trim().slice(0, 24)} ${Math.round(r.height)}`);
      }
      return bad;
    }, touch ? 44 : 24);
    expect(small, `${path} controls under ${touch ? 44 : 24}px`).toEqual([]);
  }
});
// end P2e Task 1

// P2e Task 2: feedback components in the real browser.
// Ways it can fail, written first:
// 1. a failed read blanks the page or shows a bare line with no way out (no Retry);
// 2. Retry does not refetch, or the notice stays after the API recovers;
// 3. the confirm dialog lets Tab reach the page behind it, or Escape does the action;
// 4. a page shows "Loading…" text, or scrolls sideways / fails axe while a notice is up.
test("a failed read shows a Notice with Retry, and Retry recovers", async ({ page, request }, info) => {
  const seeded = await seedDelivery(request);
  let broken = true;
  await page.route(`**/api/tasks/${seeded.delivered}`, (route) =>
    broken && route.request().method() === "GET"
      ? route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "The server hiccuped." }) })
      : route.continue(),
  );
  await page.goto(`/app/tasks/${seeded.delivered}`);
  const notice = page.getByRole("alert").filter({ hasText: "The server hiccuped." });
  await expect(notice).toBeVisible({ timeout: 30_000 });
  await expect(page.getByText("Loading…")).toHaveCount(0);
  await checkPage(page, "task load error");
  await page.screenshot({ path: `e2e/screens/p2e-t2-notice-error-${info.project.name}.png`, fullPage: true });
  broken = false;
  await notice.getByRole("button", { name: "Retry" }).click();
  await expect(notice).toHaveCount(0);
  await expect(page.getByRole("heading", { level: 1, name: "Ship the health endpoint" })).toBeVisible(); // P2e Task 4
  await checkPage(page, "task after retry");
});

test("ConfirmDialog: focus stays inside, Escape closes without acting", async ({ page, request }, info) => {
  const seeded = await seedDelivery(request);
  await page.goto(`/app/tasks/${seeded.gate}/plan`);
  const open = page.getByRole("button", { name: "Cancel delivery" });
  await open.click(); // P2e Task 4: the bar sits above the phone's tab bar now

  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("nothing is built");
  await expect(dialog.getByRole("button", { name: "Keep it" })).toBeFocused();
  for (let i = 0; i < 4; i++) {
    await page.keyboard.press("Tab");
    expect(await dialog.evaluate((d) => d.contains(document.activeElement)), `Tab ${i + 1} left the dialog`).toBe(true);
  }
  await checkPage(page, "confirm dialog");
  await page.screenshot({ path: `e2e/screens/p2e-t2-confirm-${info.project.name}.png` });
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(open).toBeFocused();
  // nothing was cancelled: the plan bar is still there
  await expect(page.getByRole("group", { name: "Plan decision" })).toBeVisible();
});

// P2e Task 2 fix round 1: Done happens unless Undo is tapped, even if the page goes away.
test("Done sent during the Undo window survives leaving the page", async ({ page, request }, info) => {
  for (const how of ["app link", "page hide"] as const) {
    const created = await request.post("/api/tasks", {
      data: { title: `Done survives ${how} ${info.project.name}`, repo: "app" },
    });
    expect(created.status()).toBe(201);
    const id = (await created.json()).id as string;
    await page.goto(`/app/tasks/${id}`);
    await (await details(page)).getByRole("button", { name: "Done", exact: true }).click(); // P2e Task 4
    await expect(page.getByText("Marking this task done in 5 s")).toBeVisible();
    await expect((await details(page)).getByRole("button", { name: "Done", exact: true })).toBeDisabled();
    if (info.project.name === "phone") await page.keyboard.press("Escape"); // close the sheet
    if (how === "app link") {
      await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: /^Home/ }).first().click(); // P2e Task 5: Home
    } else {
      // A synthetic pagehide: a real unload drops the test world's injected Tailscale header, so the
      // server would refuse the request (production has it from tailscale serve).
      await page.evaluate(() => window.dispatchEvent(new Event("pagehide")));
    }
    await expect.poll(async () => (await (await request.get(`/api/tasks/${id}`)).json()).status, { timeout: 4000 }).toBe("done");
  }
});

test("Undo on Done leaves the task open", async ({ page, request }, info) => {
  const created = await request.post("/api/tasks", { data: { title: `Undo keeps open ${info.project.name}`, repo: "app" } });
  const id = (await created.json()).id as string;
  await page.goto(`/app/tasks/${id}`);
  await (await details(page)).getByRole("button", { name: "Done", exact: true }).click(); // P2e Task 4
  await page.getByRole("button", { name: "Undo" }).click();
  await expect((await details(page)).getByRole("button", { name: "Done", exact: true })).toBeEnabled();
  await page.waitForTimeout(5500);
  expect((await (await request.get(`/api/tasks/${id}`)).json()).status).not.toBe("done");
});
// end P2e Task 2

// P2e Task 4: the task page (UI review U4, U10, U11), one page per state of the
// plan's Review Focus 2 (tests/e2e/p2e_tasks.py seeds them through the real API).
// Ways it can fail, written first:
// 1. a state shows the wrong pill, stepper, sentence, or not exactly one action;
// 2. on a phone the sentence or the action is below the first screen, or engineer
//    data (Done, ids) is on it;
// 3. a page scrolls sideways or fails axe, in light or dark, with Details open or not;
// 4. Details is not a column on a desktop, or the phone's sheet does not open;
// 5. the plan gate's bar is under the tab bar on a phone (the T2 note), on the task
//    page or the plan page;
// 6. the PR card reads a CLI line instead of the PR row, or the brief renders as HTML.
const STATES: [string, string, string, string | null][] = [
  ["draft", "Draft", "Not started yet.", "Start delivery"],
  ["plan_gate", "Needs you", "Waiting for you to approve the plan.", "Review plan"],
  ["build_round_2", "Working", "Builder is fixing review notes (round 2 of 3).", "Open run"],
  ["checks_failed", "Working", "Builder is fixing failed checks (round 1 of 3).", "Open run"],
  ["review_changes", "Working", "Builder is fixing review notes (round 1 of 3).", "Open run"],
  ["pr_failing_checks", "Failed", "PR #41 is open, but its checks are failing.", "Open on GitHub"],
  ["merged", "Done", "PR #42 was merged.", "Open on GitHub"],
  ["cancelled", "Cancelled", "This task was cancelled.", null],
  ["stuck", "Stuck", "Builder stopped making progress. Retry it or take over.", "Retry"],
  ["capacity_blocked", "Waiting", "Waiting for a free account to plan.", "See accounts"], // P2e Task 5 (R6)
];

async function taskStates(request: APIRequestContext): Promise<Record<string, string>> {
  return control(request, "/_test/task_states", {});
}

/** Is the whole box inside the first screen (above the tab bar on a phone)? */
async function onFirstScreen(page: Page, box: { y: number; height: number } | null): Promise<boolean> {
  const bottom = await page.evaluate(() => {
    const bar = document.querySelector(".tabbar");
    return bar ? bar.getBoundingClientRect().top : window.innerHeight;
  });
  return box !== null && box.y >= 0 && box.y + box.height <= bottom;
}

test("the task page in every state: pill, stepper, sentence and one action", async ({ page, request }, info) => {
  const ids = await taskStates(request);
  const phone = info.project.name === "phone";
  const pages: Record<string, unknown> = {};
  for (const [world, word, sentence, action] of STATES) {
    await page.emulateMedia({ colorScheme: "light" });
    await page.goto(`/app/tasks/${ids[world]}`);
    const header = page.locator("header.page-header");
    await expect(header.getByTestId("task-status")).toContainText(word);
    const said = header.getByText(sentence, { exact: true });
    await expect(said).toBeVisible();
    const actions = header.locator(".page-action a, .page-action button");
    await expect(actions).toHaveCount(action ? 1 : 0);
    if (action) await expect(actions.first()).toHaveText(action);
    await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);
    const stepper = page.getByRole("list", { name: "Stages" });
    const steps = await stepper.locator("li").evaluateAll((lis) =>
      lis.map((li) => `${li.getAttribute("data-stage")}:${li.getAttribute("data-state")}`),
    );
    const openCards = await page.locator(".stage-card[data-open=true]").evaluateAll((cs) =>
      cs.map((c) => c.getAttribute("data-stage")),
    );
    const firstScreen = phone
      ? {
          sentence: await onFirstScreen(page, await said.boundingBox()),
          action: action ? await onFirstScreen(page, await actions.first().boundingBox()) : null,
          done_hidden: (await page.getByRole("button", { name: "Done", exact: true }).count()) === 0,
        }
      : null;
    if (firstScreen) {
      expect(firstScreen.sentence, `${world}: the sentence is below the first screen`).toBe(true);
      if (action) expect(firstScreen.action, `${world}: the action is below the first screen`).toBe(true);
      expect(firstScreen.done_hidden, `${world}: Done is on the phone's first screen`).toBe(true);
    } else {
      await expect(page.getByRole("region", { name: "Details" })).toBeVisible();
    }
    for (const scheme of ["light", "dark"] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await checkPage(page, `task ${world} ${scheme}`);
    }
    await page.emulateMedia({ colorScheme: "light" });
    await page.screenshot({ path: `e2e/screens/p2e-t4-${world}-${info.project.name}.png`, fullPage: true });
    pages[world] = { pill: word, sentence, action, steps, open_cards: openCards, first_screen: firstScreen };
  }
  const { match, rendered } = await control(request, "/_test/finish_states", { project: info.project.name, pages });
  expect(match, `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${rendered}`).toBe(true);
});

test("Details: a column on a desktop, a sheet from the header on a phone", async ({ page, request }, info) => {
  const ids = await taskStates(request);
  await page.goto(`/app/tasks/${ids.build_round_2}`);
  let details;
  if (info.project.name === "phone") {
    await page.getByRole("button", { name: "Details" }).click();
    details = page.getByRole("dialog", { name: "Details" });
  } else {
    details = page.getByRole("region", { name: "Details" });
  }
  await expect(details.getByRole("button", { name: "Done", exact: true })).toBeVisible();
  await expect(details.getByRole("button", { name: "Copy branch name" })).toBeVisible();
  await details.getByRole("button", { name: /^Every step/ }).click();
  await expect(details.getByRole("list", { name: "Delivery phases" })).toBeVisible();
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await checkPage(page, `details ${scheme}`);
  }
  await page.emulateMedia({ colorScheme: "light" });
  await page.screenshot({ path: `e2e/screens/p2e-t4-details-${info.project.name}.png` });
  if (info.project.name === "phone") {
    await page.keyboard.press("Escape");
    await expect(details).toHaveCount(0);
  }
});

test("the plan gate: buttons in the card on a desktop, a bar above the tab bar on a phone", async ({ page, request }, info) => {
  const ids = await taskStates(request);
  const seeded = await seedDelivery(request);
  await page.goto(`/app/tasks/${ids.plan_gate}`);
  const plan = page.getByTestId("stage-plan");
  await expect(plan.getByText("A CSV per invoice")).toBeVisible();
  if (info.project.name === "phone") {
    const bar = page.getByRole("group", { name: "Plan decision" });
    await expect(bar.getByRole("button", { name: "Approve plan" })).toBeVisible();
    await expect(plan.getByRole("button", { name: "Approve plan" })).toHaveCount(0);
    for (const path of [`/app/tasks/${ids.plan_gate}`, `/app/tasks/${seeded.gate}/plan`]) {
      await page.goto(path);
      const toolbar = page.getByRole("group", { name: "Plan decision" });
      await expect(toolbar).toBeVisible();
      expect(await onFirstScreen(page, await toolbar.boundingBox()), `${path}: the bar is under the tab bar`).toBe(true);
      // the button is what a tap there hits (nothing covers it)
      const hit = await toolbar.getByRole("button").first().evaluate((b) => {
        const r = b.getBoundingClientRect();
        return b.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
      });
      expect(hit, `${path}: something covers the bar`).toBe(true);
    }
  } else {
    await expect(plan.getByRole("button", { name: "Approve plan" })).toBeVisible();
    await expect(page.getByTestId("sticky-bar")).toHaveCount(0); // P2e final fix: the card is a "Plan decision" group too
  }
  await page.goto(`/app/tasks/${ids.plan_gate}`);
  await checkPage(page, "plan gate");
});

test("the PR card is a PR row; the brief is plain text", async ({ page, request }) => {
  const ids = await taskStates(request);
  await page.goto(`/app/tasks/${ids.pr_failing_checks}`);
  const row = page.getByTestId("stage-pr").getByTestId("pr-row");
  await expect(row.locator(".pr-state")).toHaveText("Open");
  await expect(row).toContainText("#41");
  await expect(row).toContainText("1 failing");
  await expect(row).toContainText("0 open comments");
  await expect(row.getByRole("link", { name: /^Open .*#41 on GitHub$/ })).toHaveAttribute(
    "href",
    "https://github.com/octo/app/pull/41",
  );
  await page.goto(`/app/tasks/${ids.draft}`);
  await page.getByRole("button", { name: /^Brief/ }).click();
  const brief = page.locator(".brief-text");
  await expect(brief).toContainText("**Bold** <img src=x onerror=alert(1)> stays text.");
  expect(await brief.locator("img, strong, a").count()).toBe(0);
});
// end P2e Task 4

// P2e Task 5: Home, Tasks, the new places and the old links.
// Ways it can fail, written first:
// 1. Home on a phone in daylight does not answer the four questions in words,
//    in order (needs you, moving, ready, capacity), each needs-you card with a
//    button; or it fails axe / scrolls sideways in light or dark;
// 2. an empty Home is blank, or has no way to start a task;
// 3. a failed refresh blanks Home instead of keeping the data under a notice
//    with Retry; Retry does not recover;
// 4. an old link (/inbox, /agents, /questions/:id, /runs/:id, /tasks/:id,
//    /tasks/:id/plan, /tasks/new, /chat) lands on "Not found." or under the
//    wrong tab;
// 5. a swipe left (phone) or the menu (desktop) does not snooze on the
//    server, or Undo does not bring the task back.
async function homeWorld(request: APIRequestContext): Promise<Record<string, string>> {
  return control(request, "/_test/home_world", {});
}

const mainTab = (page: Page, name: string) =>
  page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: new RegExp(`^${name}`) });

/** The world names of the T4 and home worlds' rows in a list, in order (other
 * tests add drafts of their own, which are left out). */
async function worldRows(list: ReturnType<Page["getByRole"]>, ids: Record<string, string>): Promise<string[]> {
  const names = Object.fromEntries(Object.entries(ids).map(([world, id]) => [id, world]));
  const shown = await list.locator("li[data-task]").evaluateAll((els) => els.map((e) => e.getAttribute("data-task") ?? ""));
  return shown.filter((id) => id in names).map((id) => names[id]!);
}

/** The world's needs-you cards (Task 4's plan gate and stall questions), by title. */
async function worldCards(needs: ReturnType<Page["getByRole"]>): Promise<string[]> {
  const keys = ["question:q_p2e_gate", "stuck:q_p2e_stuck"];
  const out: string[] = [];
  for (const key of keys) {
    const card = needs.locator(`li[data-key="${key}"]`);
    if (await card.count()) out.push(`${await card.locator(".action-title").innerText()} / ${await card.locator(".action-choices button.primary").innerText()}`);
  }
  return out;
}

/** The world's moving tasks in the Tasks list's order (no top-5 cut). */
async function movingOrder(request: APIRequestContext, ids: Record<string, string>): Promise<string[]> {
  const names = Object.fromEntries(Object.entries(ids).map(([world, id]) => [id, world]));
  type Row = { task: { id: string; stage: { reason: string } | null }; section: string };
  const rows = (await (await request.get("/api/task-list")).json()).rows as Row[];
  // Home's Moving leaves out a watched PR (it is under Ready)
  return rows
    .filter((r) => r.section === "moving" && r.task.id in names && r.task.stage?.reason !== "watching")
    .map((r) => names[r.task.id]!);
}

test("home answers the four questions", async ({ page, request }, info) => {
  const ids = await homeWorld(request);
  const project = info.project.name;
  const steps: Record<string, unknown>[] = [];
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/");
    await expect(page.getByRole("heading", { level: 1, name: "Home" })).toBeVisible();
    await expect(mainTab(page, "Home")).toHaveAttribute("aria-current", "page");
    const needs = page.getByRole("region", { name: "Needs you" });
    await expect(needs.getByText("A plan is ready for your approval").first()).toBeVisible();
    const regions = await page.locator("main [role=region], main section[aria-label]").evaluateAll((els) =>
      els.map((e) => e.getAttribute("aria-label")).filter((l) => ["Needs you", "Moving", "Ready", "Capacity"].includes(l ?? "")),
    );
    expect(regions).toEqual(["Needs you", "Moving", "Ready", "Capacity"]);
    // every needs-you card (a DecisionCard, fix round 1) has its one primary button
    const cards = needs.locator("li.decision-row");
    for (const card of await cards.all()) await expect(card.locator(".action-choices button.primary")).toHaveCount(1);
    // fix round 1: a task that needs you with no Inbox item (the PR whose checks fail) is here too
    await expect(needs.locator(`li[data-task="${ids.pr_failing_checks}"]`)).toBeVisible();
    // fix round 1: on a phone, Needs you starts on the first screen
    if (project === "phone") {
      expect(await onFirstScreen(page, await needs.getByRole("heading", { level: 2 }).boundingBox())).toBe(true);
    }
    const moving = page.getByRole("region", { name: "Moving" });
    const ready = page.getByRole("region", { name: "Ready" });
    const readyRow = ready.locator(`li[data-task="${ids.ready}"]`);
    await expect(readyRow.locator(".task-row-title")).toHaveAttribute("href", `/app/tasks/${ids.ready}`);
    await expect(readyRow.getByTestId("pr-row")).toContainText("#43");
    await expect(readyRow.getByTestId("pr-row")).toContainText("2 of 2 passed");
    const capacity = page.getByRole("region", { name: "Capacity" });
    await expect(capacity).toContainText("claude-a");
    await expect(capacity).toContainText("54% left");
    // R6: the task waiting for an account says where to look
    const blocked = moving.locator(`li[data-task="${ids.capacity_blocked}"]`);
    await expect(blocked.getByRole("link", { name: "See accounts" })).toHaveAttribute("href", "/app/settings/accounts");
    await checkPage(page, `home ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2e-t5-home-${scheme}-${project}.png`, fullPage: true });
    if (scheme === "light") {
      // Home lists the newest moving tasks first, the top 5; other tests add
      // drafts above them, so the world's rows on Home are a prefix of the
      // world's order on the Tasks list (the artifact records that order).
      const onHome = await worldRows(moving, ids);
      expect((await movingOrder(request, ids)).slice(0, onHome.length)).toEqual(onHome);
      steps.push({
        step: "home",
        regions,
        // fix round 1: only this world's rows, so the entry matches when the test runs alone
        needs_you: await worldCards(needs),
        needs_you_tasks: await worldRows(needs, ids),
        moving_order: await movingOrder(request, ids),
        ready: await worldRows(ready, ids),
        ready_pr: (await readyRow.getByTestId("pr-row").innerText()).replace(/\s+/g, " ").trim(),
        // P2e final fix: a cooling account says so; its end is the clock's, so the artifact holds "<time>"
        capacity: (await capacity.locator("li").allInnerTexts()).map((t) =>
          t.replace(/\s+/g, " ").trim().replace(/cooling until [^·]*·/, "cooling until <time> ·"),
        ),
      });
    }
  }
  if (project === "desktop") {
    await expect(page.getByRole("complementary", { name: "Crew" })).toBeVisible();
    await expect(page.getByRole("button", { name: "New task" }).first()).toBeVisible();
  } else {
    // the floating New task button sits above the tab bar
    const fab = page.locator(".new-task-fab");
    const bar = await page.locator(".tabbar").boundingBox();
    const box = await fab.boundingBox();
    expect(box!.y + box!.height).toBeLessThanOrEqual(bar!.y);
  }
  const { match, rendered } = await control(request, "/_test/finish_home", { project, steps });
  expect(match, rendered).toBe(true);
});

test("empty home says nothing needs you, with New task", async ({ page }, info) => {
  await page.route("**/api/home", (route) =>
    route.fulfill({
      json: {
        needs_you: [], moving: [], ready: [], review: [], capacity: [],
        counts: { needs_you: 0, moving: 3, ready: 0, snoozed: 0, done: 0 },
      },
    }),
  );
  await page.route("**/api/linear/issues*", (route) => route.fulfill({ json: [] }));
  await page.goto("/app/");
  const needs = page.getByRole("region", { name: "Needs you" });
  await expect(needs.getByRole("heading", { name: "Nothing needs you." })).toBeVisible();
  await expect(needs.getByText("3 tasks are moving.")).toBeVisible();
  await checkPage(page, "empty home");
  await page.screenshot({ path: `e2e/screens/p2e-t5-home-empty-${info.project.name}.png`, fullPage: true });
  await needs.getByRole("button", { name: "New task" }).click();
  await expect(page.getByRole("dialog", { name: "New task" })).toBeVisible();
  // Deliver first and preselected, in plain words
  await expect(page.getByRole("radio", { name: "Plan, build and open a PR" })).toBeChecked();
});

test("home with the API failing keeps its data under a notice with Retry", async ({ page, request }) => {
  const ids = await homeWorld(request);
  await page.goto("/app/");
  const ready = page.getByRole("region", { name: "Ready" }).locator(`li[data-task="${ids.ready}"]`);
  await expect(ready).toBeVisible();
  await page.waitForLoadState("networkidle");
  let broken = true;
  await page.route("**/api/home", (route) =>
    broken ? route.fulfill({ status: 503, json: { detail: "The server is busy." } }) : route.continue(),
  );
  // any event refreshes Home: a pin on the Tasks list, through the API
  expect((await request.post(`/api/task-list/${ids.draft}/pin`)).ok()).toBe(true);
  const notice = page.getByRole("alert").filter({ hasText: "The server is busy." });
  await expect(notice).toBeVisible({ timeout: 15_000 });
  await expect(ready).toBeVisible();
  await expect(page.getByRole("region", { name: "Needs you" }).getByText("A plan is ready for your approval").first()).toBeVisible();
  await checkPage(page, "home failing");
  broken = false;
  await notice.getByRole("button", { name: "Retry" }).click();
  await expect(notice).toHaveCount(0);
  expect((await request.post(`/api/task-list/${ids.draft}/unpin`)).ok()).toBe(true);
});

test("redirects: old links land in the right place", async ({ page, request }) => {
  const ids = await homeWorld(request);
  const task = await (await request.get(`/api/tasks/${ids.build_round_2}`)).json();
  const runId = task.runs[0].id as string;
  const cases: [string, RegExp, string][] = [
    ["/app/inbox", /\/app\/?$/, "Home"],
    ["/app/agents", /\/app\/tasks\?view=moving$/, "Tasks"],
    ["/app/questions", /\/app\/?$/, "Home"],
    ["/app/chat", /\/app\/chat$/, "Chat"],
    [`/app/runs/${runId}`, new RegExp(`/app/runs/${runId}$`), "Tasks"],
    [`/app/tasks/${ids.plan_gate}`, new RegExp(`/app/tasks/${ids.plan_gate}$`), "Tasks"],
    [`/app/tasks/${ids.plan_gate}/plan`, new RegExp(`/app/tasks/${ids.plan_gate}/plan$`), "Tasks"],
  ];
  for (const [from, to, tab] of cases) {
    await page.goto(from);
    await expect(page).toHaveURL(to);
    await expect(mainTab(page, tab)).toHaveAttribute("aria-current", "page");
    await expect(page.getByText("Not found.")).toHaveCount(0);
  }
  // a run question's deep link (Telegram) opens under Home; a workflow one lives on its plan page
  const items = await (await request.get("/api/inbox/items")).json();
  const asked = items.items.find((i: { href: string }) => i.href.startsWith("/questions/"));
  if (asked) {
    await page.goto(`/app${asked.href}`);
    await expect(mainTab(page, "Home")).toHaveAttribute("aria-current", "page");
    await expect(page.getByText("Not found.")).toHaveCount(0);
  }
  // /tasks/new opens the New task sheet over Home; Escape goes to Home
  await page.goto("/app/tasks/new");
  await expect(page.getByRole("dialog", { name: "New task" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(/\/app\/?$/);
  await expect(page.getByRole("heading", { level: 1, name: "Home" })).toBeVisible();
  // the task page's back link goes to Tasks
  await page.goto(`/app/tasks/${ids.plan_gate}`);
  await page.getByRole("link", { name: /Tasks/ }).filter({ hasNot: page.locator("nav a") }).first().click();
  await expect(page).toHaveURL(/\/app\/tasks$/);
});

test("Tasks: snooze with Undo (a swipe on a phone, the menu on a desktop)", async ({ page, request }, info) => {
  const ids = await homeWorld(request);
  const phone = info.project.name === "phone";
  const sectionOf = async (id: string | undefined) =>
    ((await (await request.get("/api/task-list")).json()).rows as { task: { id: string }; section: string }[]).find(
      (r) => r.task.id === id,
    )?.section;
  await page.goto("/app/tasks?view=moving");
  await expect(page.getByRole("heading", { level: 1, name: "Tasks" })).toBeVisible();
  const moving = page.getByRole("region", { name: "Moving" });
  const row = moving.locator(`li[data-task="${ids.review_changes}"]`);
  await expect(row).toBeVisible();
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await checkPage(page, `tasks ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2e-t5-tasks-${scheme}-${info.project.name}.png`, fullPage: true });
  }
  if (phone) {
    await row.scrollIntoViewIfNeeded();
    const box = (await row.locator(".task-row-line").boundingBox())!;
    const x = box.x + box.width - 4;
    const y = box.y + box.height / 2;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x - 140, y, { steps: 8 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)).toBe(false);
    await page.mouse.up();
  } else {
    await row.getByRole("button", { name: /^Actions for/ }).click();
    await expect(page.getByRole("menu")).toBeVisible();
    await checkPage(page, "tasks menu");
    await page.getByRole("menuitem", { name: "Snooze 1 hour" }).click();
  }
  await expect(page.getByText(/^Snoozed until/)).toBeVisible();
  await expect.poll(() => sectionOf(ids.review_changes)).toBe("snoozed");
  await expect(page.getByRole("region", { name: "Snoozed" }).locator(`li[data-task="${ids.review_changes}"]`)).toBeVisible();
  await page.getByRole("button", { name: "Undo", exact: true }).click();
  await expect.poll(() => sectionOf(ids.review_changes)).toBe("moving");
  await expect(row).toBeVisible();
});
// fix round 1: Done with Undo from the Tasks list. An open task's Done waits
// out the Undo window (Undo leaves it open); a delivery already closed when
// its PR opened settles to Done on the server, and Undo brings it back.
test("Tasks: Done and Undo from the row menu", async ({ page, request }, info) => {
  const ids = await homeWorld(request);
  const sectionOf = async (id: string | undefined) =>
    ((await (await request.get("/api/task-list")).json()).rows as { task: { id: string }; section: string }[]).find(
      (r) => r.task.id === id,
    )?.section;
  const created = await request.post("/api/tasks", { data: { title: `Done undo ${info.project.name}`, repo: "app" } });
  const open = (await created.json()).id as string;
  await page.goto("/app/tasks?view=moving");
  const menuOf = async (id: string) => {
    const row = page.locator(`li[data-task="${id}"]`);
    await row.scrollIntoViewIfNeeded();
    await row.getByRole("button", { name: /^Actions for/ }).click();
    await page.getByRole("menuitem", { name: "Done" }).click();
  };
  // an open task: Done, then Undo inside the window: it stays open
  await menuOf(open);
  await expect(page.getByText("Marking this task done in 5 s")).toBeVisible();
  await page.getByRole("button", { name: "Undo", exact: true }).click();
  await page.waitForTimeout(5500);
  expect((await (await request.get(`/api/tasks/${open}`)).json()).status).toBe("draft");
  // the closed delivery with an open PR: Done settles it, Undo brings it back
  await menuOf(ids.ready!);
  await expect.poll(() => sectionOf(ids.ready)).toBe("done");
  await expect(page.getByRole("region", { name: "Done" }).locator(`li[data-task="${ids.ready}"]`)).toBeVisible();
  await page.getByRole("button", { name: "Undo", exact: true }).click();
  await expect.poll(() => sectionOf(ids.ready)).toBe("moving");
});
// end P2e Task 5

// P2e Task 6: the oldest open decision docks above the composer.
// Ways it can fail, written first:
// 1. the newest decision docks, or the counter is missing;
// 2. the docked card keeps a second live copy in the thread;
// 3. answering the docked one leaves "1 of 2", or docks nothing next;
// 4. the dock covers the composer, scrolls the page sideways or fails axe.
// The two approvals are served by the page (route-mocked), since the test
// world holds one decision at most; the answer POST flips the served state.
test("two pending decisions: the oldest docks, answering it makes the counter 1 of 1", async ({ page }, info) => {
  const card = (id: string, task: string, at: string, answered = false) => ({
    question_id: id, run_id: "r_x", task_id: "t_x", task_title: task, role: "planner", role_label: "Planner",
    repo: "app", runtime: "claude", kind: "read", kind_label: "reads code", tool: "Bash",
    heading: "Agent wants to run a command", description: "", lines: ["$ cat docs/ledger.md"],
    status: answered ? "answered" : "pending", outcome: answered ? "allowed" : "pending",
    outcome_line: answered ? "Allowed by you · 14:03" : "", created_at: at,
    answered_at: answered ? "2026-10-07T14:03:00+00:00" : null, offer: null, group: `g_${id}`, note: "", grant_id: null,
  });
  const answered = new Set<string>();
  const posted: string[] = [];
  await page.route("**/api/approvals", (route) =>
    route.fulfill({
      json: {
        cards: [
          card("q_new", "Newer task", "2026-10-07T14:02:00+00:00", answered.has("q_new")),
          card("q_old", "Older task", "2026-10-07T14:01:00+00:00", answered.has("q_old")),
        ],
        groups: [], notices: [],
      },
    }),
  );
  // the world may hold a seeded plan gate; this test is about the two approvals
  await page.route("**/api/inbox", async (route) => {
    const real = await route.fetch();
    await route.fulfill({ response: real, json: { ...(await real.json()), questions: [] } });
  });
  await page.route("**/api/questions/*/answer", (route) => {
    posted.push(route.request().url().split("/").at(-2)!);
    answered.add(posted.at(-1)!);
    return route.fulfill({ json: { id: "q", status: "answered" } });
  });
  for (const scheme of ["light", "dark"] as const) {
    answered.clear();
    posted.length = 0;
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/chat"); // P2e Task 5: Chat moved to /chat
    const dock = page.getByTestId("decision-dock");
    await expect(dock.getByTestId("dock-count")).toContainText("1 of 2");
    await expect(dock.locator('[data-question-id="q_old"]')).toHaveCount(1);
    await expect(page.locator('[data-question-id="q_old"]')).toHaveCount(1);
    await expect(page.locator('[data-question-id="q_new"]')).toHaveCount(1);
    await expect(dock.locator('[data-question-id="q_new"]')).toHaveCount(0);
    const composer = page.getByLabel("Message to the orchestrator");
    const box = (await dock.boundingBox())!;
    const field = (await composer.boundingBox())!;
    expect(box.y + box.height, "dock sits above the composer").toBeLessThanOrEqual(field.y + 1);
    await checkPage(page, `chat dock ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2e-t6-dock-${scheme}-${info.project.name}.png` });
    await dock.getByRole("button", { name: "Allow" }).click();
    await expect(dock.getByTestId("dock-count")).toContainText("1 of 1");
    await expect(dock.locator('[data-question-id="q_new"]')).toHaveCount(1);
    await expect(page.locator('[data-question-id="q_old"]')).toHaveCount(1); // resolved, in the thread
    await expect(dock).toBeFocused(); // focus lands on the dock region, never a choice button
    await dock.getByRole("button", { name: "Allow" }).click(); // the second decision answers too
    await expect(page.getByTestId("dock-count")).toHaveCount(0);
    await expect(page.getByTestId("decision-dock-empty")).toBeFocused();
    expect(posted).toEqual(["q_old", "q_new"]);
  }
});
// end P2e Task 6

// P2e Task 9: Settings in six groups, with the Appearance choice.
// Ways it can fail, written first:
// 1. the saved choice paints after the page (a flash of the wrong theme on reload);
// 2. the radios do not apply or save the choice, or System does not clear it;
// 3. a phone has no list, or a group has no way back; desktop has no side nav;
// 4. a group scrolls sideways or fails axe in one theme.
test("Settings groups: list on a phone, side nav on desktop, axe in both themes", async ({ page }, info) => {
  const phone = info.project.name === "phone";
  const slugs = ["general", "repositories", "agents", "accounts", "integrations", "improve", "advanced"]; // P5a Task 8: Improve
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/settings");
    if (phone) {
      await expect(page.getByRole("heading", { level: 1, name: "Settings" })).toBeVisible();
      await expect(page.getByRole("navigation", { name: "Settings" }).getByRole("link")).toHaveCount(7); // P5a Task 8: Improve
    } else {
      await expect(page.getByRole("heading", { level: 1, name: "General" })).toBeVisible();
      await expect(page.getByRole("navigation", { name: "Settings" }).getByRole("link")).toHaveCount(7); // P5a Task 8: Improve
    }
    await checkPage(page, `settings ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2e-t9-settings-${scheme}-${info.project.name}.png`, fullPage: true });
    for (const slug of slugs) {
      await page.goto(`/app/settings/${slug}`);
      await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
      if (phone) await expect(page.getByRole("link", { name: "‹ Settings" })).toBeVisible();
      await checkPage(page, `settings/${slug} ${scheme}`);
    }
  }
  await page.goto("/app/settings/advanced");
  const fold = page.locator("details.advanced-fold");
  expect(await fold.evaluate((d: HTMLDetailsElement) => d.open)).toBe(false);
});

test("the Appearance choice saves and paints before the page, with no flash", async ({ page }, info) => {
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/app/settings/general");
  const group = page.getByRole("radiogroup", { name: "Appearance" });
  await group.getByRole("radio", { name: "Light" }).check();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  expect(await page.evaluate(() => localStorage.getItem("sb.theme"))).toBe("light");
  await checkPage(page, "general light");
  await page.screenshot({ path: `e2e/screens/p2e-t9-appearance-light-${info.project.name}.png`, fullPage: true });
  // reload: the attribute is already set when <body> first exists
  await page.addInitScript(() => {
    const seen = { theme: "unset" as string | null };
    (window as unknown as { __firstPaint: typeof seen }).__firstPaint = seen;
    const mo = new MutationObserver(() => {
      if (document.body) {
        seen.theme = document.documentElement.getAttribute("data-theme");
        mo.disconnect();
      }
    });
    mo.observe(document, { childList: true, subtree: true });
  });
  await page.reload();
  expect(await page.evaluate(() => (window as unknown as { __firstPaint: { theme: string | null } }).__firstPaint.theme)).toBe("light");
  await expect(group.getByRole("radio", { name: "Light" })).toBeChecked();
  expect(await page.evaluate(() => getComputedStyle(document.body).backgroundColor)).toBe("rgb(244, 248, 251)");
  await group.getByRole("radio", { name: "System" }).check();
  await expect(page.locator("html")).not.toHaveAttribute("data-theme", /.+/);
  expect(await page.evaluate(() => localStorage.getItem("sb.theme"))).toBeNull();
  await group.getByRole("radio", { name: "Dark" }).check();
  expect(await page.evaluate(() => getComputedStyle(document.body).backgroundColor)).toBe("rgb(11, 11, 13)");
  await checkPage(page, "general dark");
});
// end P2e Task 9

// P2e Task 8: the palette finds work. Ways it can fail, written first:
// 1. a task or PR visible on Home cannot be found by its title or number;
// 2. the palette fails axe or scrolls the page sideways, in either theme;
// 3. on a phone it cannot be opened (no keyboard), or its list runs off the screen;
// 4. key hints show on a touch screen, or are missing with a mouse.
test("palette finds a task by title and a PR by number, with axe in both themes", async ({ page, request }, info) => {
  await homeWorld(request);
  const home = (await (await request.get("/api/home")).json()) as {
    ready: { task: { id: string; title: string; short_title: string }; pr: { number: number } }[];
  };
  const ready = home.ready[0]!;
  const title = ready.task.short_title || ready.task.title;
  const phone = info.project.name === "phone";
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/");
    await expect(page.getByRole("heading", { level: 1, name: "Home" })).toBeVisible();
    if (phone) await page.getByRole("button", { name: "Search" }).click();
    else await page.keyboard.press("Control+k");
    const dialog = page.getByRole("dialog", { name: "Command palette" });
    await expect(dialog).toBeVisible();
    const box = (await dialog.boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(page.viewportSize()!.width);
    // key hints: a mouse has keys, a touch screen has none
    const hint = dialog.getByRole("option", { name: "Tasks" }).locator("kbd").first();
    if (phone) await expect(hint).toBeHidden();
    else await expect(hint).toBeVisible();
    await expect(dialog.getByRole("option", { name: /New delivery/ })).toBeVisible();
    await checkPage(page, `palette ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2e-t8-palette-${scheme}-${info.project.name}.png` });
    await dialog.getByRole("combobox").fill(`#${ready.pr.number}`);
    await expect(dialog.getByRole("option", { name: new RegExp(`PR #${ready.pr.number}`) }).first()).toBeVisible();
    await dialog.getByRole("combobox").fill(title);
    // a run can share the task's title: look in the Tasks group
    const tasksGroup = dialog
      .locator("[cmdk-group]")
      .filter({ has: page.locator("[cmdk-group-heading]", { hasText: /^Tasks$/ }) });
    // other tests leave tasks with the same title: pick by the id in the item's value
    await tasksGroup.locator(`[role="option"][data-value$="${ready.task.id}"]`).click();
    await expect(page).toHaveURL(new RegExp(`/app/tasks/${ready.task.id}$`));
  }
});
// P2e Task 8 fix round 1 (R10): "Approve plan of…" asks before it approves.
// Ways it can fail: Enter, Enter approves; the confirm view fails axe or
// scrolls sideways; the list is empty although a plan waits at its gate.
test("Approve plan of…: pick a task, confirm on Cancel, nothing is approved by Enter", async ({ page, request }, info) => {
  await homeWorld(request);
  const phone = info.project.name === "phone";
  const posted: string[] = [];
  await page.route("**/api/questions/*/answer", (route) => {
    posted.push(route.request().url());
    return route.abort();
  });
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/");
    await expect(page.getByRole("heading", { level: 1, name: "Home" })).toBeVisible();
    if (phone) await page.getByRole("button", { name: "Search" }).click();
    else await page.keyboard.press("Control+k");
    const dialog = page.getByRole("dialog", { name: "Command palette" });
    await dialog.getByRole("option", { name: /Approve plan of…/ }).click();
    const first = dialog.getByRole("option").first();
    await expect(first).toHaveAttribute("aria-selected", "true");
    await checkPage(page, `approve list ${scheme}`);
    await first.click();
    await expect(dialog.locator("[cmdk-group-heading]")).toContainText(/^Approve plan of .+\?$/);
    await expect(dialog.getByRole("option", { name: "Cancel" })).toHaveAttribute("aria-selected", "true");
    await expect(dialog.getByRole("option").nth(1)).toHaveText("Approve");
    await checkPage(page, `approve confirm ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2e-t8-approve-confirm-${scheme}-${info.project.name}.png` });
    await dialog.getByRole("combobox").focus();
    await page.keyboard.press("Enter"); // Cancel: back to the list, nothing sent
    await expect(dialog.locator("[cmdk-group-heading]")).toHaveText("Approve plan of");
    expect(posted).toEqual([]);
    await page.keyboard.press("Escape");
  }
});
// end P2e Task 8

// P2e Task 10: every route, light and dark, phone and desktop.
// Ways it can fail, written first:
// 1. a page has no <h1>, or two (the title in the header and another in the body);
// 2. a page scrolls sideways, or axe finds a serious or critical problem in one theme;
// 3. an internal word (phase, cycle, executor, run_id, sha256) shows on the first screen
//    outside Details;
// 4. a page shows "Not found." or a blank body;
// 5. the docs' screenshots (HOW-IT-WORKS "The dashboard") go stale: they are taken here.
const INTERNAL_WORDS = /\b(phase|cycle|executor|run_id|sha256)\b/i;
// the screenshots HOW-IT-WORKS "The dashboard" shows (name-project)
const DOC_SHOTS = new Set(["home-phone", "home-desktop", "tasks-phone", "task-plan-gate-phone", "task-pr-open-desktop"]);
test("every route: one h1, no sideways scroll, axe clean, no internal words, light and dark", async ({ page, request }, info) => {
  const ids = await homeWorld(request);
  const states = await taskStates(request);
  const task = await (await request.get(`/api/tasks/${ids.build_round_2}`)).json();
  const runId = task.runs[0].id as string;
  // a run question's deep link, the report page, a stack review and the New task sheet (fix round 1)
  const items = await (await request.get("/api/inbox/items")).json();
  const asked = items.items.find((i: { href: string }) => i.href.startsWith("/questions/"));
  expect(asked, "the world has a pending question").toBeTruthy();
  const { id: stackId } = await control(request, "/_test/stack_review", {});
  const routes: [string, string][] = [
    ["home", "/app/"],
    ["new-task", "/app/tasks/new"],
    ["question", `/app${asked.href}`],
    ["report", `/app/tasks/${states.pr_failing_checks}/report`],
    ["stack-review", `/app/stack-reviews/${stackId}`],
    ["task-draft", `/app/tasks/${states.draft}`],
    ["task-checks-failed", `/app/tasks/${states.checks_failed}`],
    ["task-review-changes", `/app/tasks/${states.review_changes}`],
    ["task-cancelled", `/app/tasks/${states.cancelled}`],
    ["task-capacity-blocked", `/app/tasks/${states.capacity_blocked}`],
    ["tasks", "/app/tasks"],
    ["tasks-moving", "/app/tasks?view=moving"],
    ["task-plan-gate", `/app/tasks/${ids.plan_gate}`],
    ["task-building", `/app/tasks/${ids.build_round_2}`],
    ["task-pr-open", `/app/tasks/${states.pr_failing_checks}`], // the Failed pill: the PR's checks fail
    ["task-merged", `/app/tasks/${states.merged}`],
    ["task-stuck", `/app/tasks/${states.stuck}`],
    ["plan", `/app/tasks/${ids.plan_gate}/plan`],
    ["run", `/app/runs/${runId}`],
    ["chat", "/app/chat"],
    ["settings", "/app/settings"],
    ...["general", "repositories", "agents", "accounts", "integrations", "advanced"].map(
      (s): [string, string] => [`settings-${s}`, `/app/settings/${s}`],
    ),
  ];
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    for (const [name, url] of routes) {
      const label = `${name} ${scheme} ${info.project.name}`;
      await page.goto(url);
      await expect(page.locator("h1:visible").first(), label).toBeVisible();
      await page.waitForLoadState("networkidle");
      expect(await page.locator("h1:visible").count(), `${label}: h1 count`).toBe(1);
      await expect(page.getByText("Not found."), label).toHaveCount(0);
      const firstScreen = await page.evaluate(() => {
        const main = document.querySelector("main") ?? document.body;
        const copy = main.cloneNode(true) as HTMLElement;
        copy.querySelectorAll(".details-panel, details, pre, code").forEach((n) => n.remove());
        return copy.innerText;
      });
      expect(firstScreen.match(INTERNAL_WORDS)?.[0] ?? null, `${label}: internal word`).toBeNull();
      await checkPage(page, label);
      if (scheme === "light" && DOC_SHOTS.has(`${name}-${info.project.name}`)) {
        await page.screenshot({ path: `e2e/screens/p2e-t10-${name}-${info.project.name}.png` });
      }
    }
  }
});

// P2e Task 10 fix round 1: the breakpoint is exact. At 1024px wide the desktop layout
// applies (Details is a column); at 1023px the phone layout does (Details is a button).
// Before: a `max-width: 1024px` query also matched at 1024, so both layouts' rules applied.
test("1024px is the desktop layout and 1023px is the phone layout", async ({ page, request }, info) => {
  test.skip(info.project.name !== "desktop", "sets its own viewport");
  const ids = await homeWorld(request);
  for (const [width, desktop] of [[1024, true], [1023, false]] as const) {
    await page.setViewportSize({ width, height: 800 });
    await page.goto(`/app/tasks/${ids.plan_gate}`);
    await page.locator("main h1").waitFor();
    await expect(page.getByRole("region", { name: "Details" }), `${width}: Details column`).toHaveCount(desktop ? 1 : 0);
    await expect(page.getByRole("button", { name: "Details", exact: true }), `${width}: Details button`).toHaveCount(desktop ? 0 : 1);
    await checkPage(page, `task ${width}`);
  }
});
// end P2e Task 10

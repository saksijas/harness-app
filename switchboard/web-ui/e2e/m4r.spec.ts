import { existsSync } from "node:fs";
import { type APIRequestContext, type Locator, type Page, chromium, expect, test } from "@playwright/test";
import { details } from "./taskPage"; // P2e Task 4

// M4R Task 13, scenario 10 (M4R spec §15): the operator on a phone (390 px)
// meets a build that stalled twice, against the real daemon, delivery
// engine, heartbeat, stall policy, caps and hook lifecycle
// (tests/e2e/m4r_server.py on the M4R E2E harness). Fakes only at the
// edges: the agents, gh, the GitHub remote, the sandbox that runs the
// hooks, the process probe, Telegram; time moves only when a control ticks
// the daemon's own tick loop on the scripted clock.
//
// The flow: the second-stall question card (the cause line, the one action
// that unblocks it first, the three stall labels, the same labels Telegram
// got) -> Continue with a note -> the task's Health card (three bars
// against the caps, the stall list, the hook runs with a failing hook's
// HTML output kept as text) and the run's heartbeat line -> a token cap ->
// the cap card (used of allowed, the top runs) -> Extend by 50% -> the
// Health card shows the extended cap. Every page is checked for horizontal
// overflow and for elements injected from agent or hook text. Facts go to
// tests/e2e/artifacts/m4r_browser.e2e.json through the server; screenshots
// and the trace stay in test-results/m4r/ (never compared). The flow waits
// on visible state only, never on sleeps.

type Step = { step: string } & Record<string, unknown>;

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

const SHOTS = "test-results/m4r";
const NOTE = "Run only tests/test_queue.py first, then the whole suite.";
const CONTINUE = "Continue (restart from checkpoint)";
const EXTEND = "Extend by 50% and continue";

async function control(request: APIRequestContext, path: string, data?: unknown) {
  const response =
    data === undefined ? await request.get(path) : await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()} ${await response.text()}`).toBeTruthy();
  return response.json();
}

/** The page's horizontal overflow in px (0 when it fits the phone). */
const overflow = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

/** Elements the dashboard never renders itself: any of them came from agent
 * or hook text. And whether an injected handler ran. */
const injected = (page: Page) =>
  page.evaluate(() => ({
    img: document.querySelectorAll("#root img").length,
    script: document.querySelectorAll("#root script").length,
    bold: document.querySelectorAll("#root b").length,
    ran: (window as unknown as { sbPwned?: string }).sbPwned ?? null,
  }));

const CLEAN = { img: 0, script: 0, bold: 0, ran: null };

async function checkPage(page: Page, name: string, checks: Record<string, unknown>) {
  const px = await overflow(page);
  expect(px, `${name} is wider than the phone`).toBeLessThanOrEqual(0);
  const found = await injected(page);
  expect(found, `${name} rendered agent or hook HTML`).toEqual(CLEAN);
  checks[name] = { overflow_px: px, injected: found };
}

async function shot(page: Page, name: string) {
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

/** A question card's visible facts: its title, its lines, its buttons in
 * order (and which one is primary). */
async function card(article: Locator) {
  const buttons = article.locator(".actions button");
  return {
    title: await article.locator("header strong").innerText(),
    lines: await article.locator(".m4r-facts > p").allInnerTexts(),
    top_runs: await article.getByRole("list", { name: "Top runs by tokens" }).getByRole("listitem").allInnerTexts(),
    buttons: await buttons.allInnerTexts(),
    primary: await article.locator(".actions button.primary").allInnerTexts(),
  };
}

/** The Health card as the operator reads it; a hook run's duration (the
 * engine's clock) is left out. */
async function health(page: Page) {
  const region = page.getByRole("region", { name: "Health" });
  const meters = await region.getByRole("meter").evaluateAll((items) =>
    items.map((m) => [
      m.getAttribute("aria-label"),
      m.getAttribute("aria-valuenow"),
      m.getAttribute("aria-valuemax"),
      (m.querySelector(".fill") as HTMLElement | null)?.style.width ?? "",
      m.classList.contains("over"),
    ]),
  );
  const stalls = await region.getByRole("list", { name: "Stalls" }).getByRole("listitem").evaluateAll((items) =>
    items.map((li) => Array.from(li.querySelectorAll("p")).map((p) => (p as HTMLElement).innerText)),
  );
  const hooks = await region.getByRole("list", { name: "Hook runs" }).getByRole("listitem").evaluateAll((items) =>
    items.map((li) => [
      ((li.querySelector("p") as HTMLElement).innerText ?? "").replace(/ · \d+\.\d s$/, ""),
      (li.querySelector("p.muted") as HTMLElement | null)?.innerText ?? "",
      (li.querySelector("pre") as HTMLElement | null)?.textContent ?? null,
    ]),
  );
  return {
    bars: await region.locator(".bar-row > p").allInnerTexts(),
    meters,
    notes: await region.locator(":scope > p.warn, :scope > p:has(> a)").allInnerTexts(),
    top_runs: await region.getByRole("list", { name: "Top runs by tokens" }).getByRole("listitem").allInnerTexts(),
    stalls,
    hooks,
  };
}

/** Telegram's question message whose buttons are set, newest last. */
async function telegramQuestion(request: APIRequestContext, marker: string) {
  let found: { lines: string[]; buttons: string[] } | undefined;
  await expect
    .poll(async () => {
      const sent: { lines: string[]; buttons: string[] }[] = await control(request, "/_test/telegram");
      found = sent.filter((m) => m.buttons.length > 0 && m.lines.some((l) => l.includes(marker))).at(-1);
      return Boolean(found);
    })
    .toBe(true);
  return found as { lines: string[]; buttons: string[] };
}

test("M4R: second stall -> Continue with a note -> Health -> cap -> Extend, on a phone", async ({ page }) => {
  const steps: Step[] = [];
  const pages: Record<string, unknown> = {};
  const answers: unknown[] = [];
  const dialogs: string[] = [];
  page.on("dialog", (d) => {
    dialogs.push(d.message());
    void d.dismiss();
  });
  page.on("requestfinished", async (request) => {
    if (request.method() !== "POST" || !/\/api\/questions\/[^/]+\/answer$/.test(request.url())) return;
    const response = await request.response();
    answers.push({
      path: new URL(request.url()).pathname,
      body: JSON.parse(request.postData() ?? "{}"),
      status: response?.status() ?? null,
    });
  });
  const nav = page.getByRole("navigation", { name: "Main" });

  // 1. The build stalls twice on the server: restarted once (a notice), then
  //    the one question. repolish Task 15: it waits in the inbox under
  //    Needs you as one "stuck" row (failures are stuck rows there).
  const world = await control(page.request, "/_test/second_stall", {});
  await page.goto("/app/");
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click();
  const failures = page.getByRole("region", { name: "Needs you" });
  const stuckRows = failures.locator('li[data-key^="stuck:"]');
  await expect(stuckRows).toHaveCount(1);
  await expect(stuckRows.getByRole("heading", { name: "Delivery stalled" })).toBeVisible(); // fix round 1: named again
  const stallLink = stuckRows.getByRole("button", { name: "Answer" }); /* P2e Task 5 fix round 1: a DecisionCard opens by its primary button */
  await checkPage(page, "inbox with the stall question", pages);
  steps.push({
    step: "1 two stalls: the inbox lists one question",
    world,
    failures: await stuckRows.locator(".action-title").allInnerTexts(), // P2e Task 5 fix round 1
  });
  // end repolish Task 15

  // 2. The second-stall card: cause, the fix first, the stall labels, the
  //    same buttons as Telegram's.
  await stallLink.click();
  const stallCard = page.getByRole("article", { name: "Delivery stalled question" });
  await expect(stallCard.getByRole("button", { name: CONTINUE })).toBeVisible();
  const stallFacts = await card(stallCard);
  expect(stallFacts.buttons).toEqual([CONTINUE, "Take over", "Scrap the delivery"]);
  expect(stallFacts.primary).toEqual([CONTINUE]);
  const tgStall = await telegramQuestion(page.request, "stalled again");
  expect(tgStall.buttons).toEqual(stallFacts.buttons);
  await checkPage(page, "stall question card", pages);
  await shot(page, "m4r-stall-card");
  steps.push({ step: "2 the second-stall card reads the cause and the fix", card: stallFacts, telegram: tgStall });

  // 3. Continue with a note.
  await stallCard.getByLabel("Note for the retry (optional)").fill(NOTE);
  const continued = page.waitForResponse(
    (r) => r.request().method() === "POST" && /\/api\/questions\/[^/]+\/answer$/.test(r.url()),
  );
  await stallCard.getByRole("button", { name: CONTINUE }).click();
  expect((await continued).status()).toBe(200);
  await expect(stallCard.getByText(/^Answered by /)).toBeVisible();
  const restart = await control(page.request, "/_test/continued", {});
  steps.push({
    step: "3 Continue with a note restarts the step from a checkpoint",
    answered: await stallCard.getByText(/^Answered by /).innerText(),
    restart,
  });

  // 4. The task's Health card: bars against the caps, the stalls, the hook
  //    runs (the failing hook's output, HTML, stays text).
  await stallCard.getByRole("link", { name: "Queue answers 409" }).click();
  await details(page); // P2e Task 4: Health and the runs are in Details
  const region = page.getByRole("region", { name: "Health" });
  await expect(region.getByRole("list", { name: "Stalls" }).getByRole("listitem")).toHaveCount(2);
  for (const summary of await region.locator("details > summary").all()) await summary.click();
  const before = await health(page);
  expect(before.hooks.some(([, , tail]) => tail?.includes("<img src=x"))).toBe(true);
  await checkPage(page, "task page with the Health card", pages);
  await region.scrollIntoViewIfNeeded();
  await shot(page, "m4r-health");
  steps.push({ step: "4 the Health card: bars, stalls, hook runs", health: before });

  // 5. The continued run's heartbeat line.
  await page.getByRole("list", { name: "Runs" }).locator(`a[href$="/runs/${restart.run_id}"]`).click(); // repolish Task 7 (C29)
  // repolish Task 11: the heartbeat line lives under the run's Details.
  await page.locator(".run-details > summary").click();
  const beat = page.getByLabel("Heartbeat");
  await expect(beat).toBeVisible();
  await checkPage(page, "run page with the heartbeat", pages);
  steps.push({ step: "5 the run page's heartbeat line", heartbeat: await beat.innerText() });

  // 6. The token cap: the cap card, Extend by 50%.
  const capped = await control(page.request, "/_test/cap", {});
  // repolish Task 15: the cap question is the one stuck row in Needs you
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click();
  await expect(stuckRows).toHaveCount(1);
  await expect(stuckRows.getByRole("heading", { name: "Over its budget" })).toBeVisible(); // fix round 1: named again
  const capLink = stuckRows.getByRole("button", { name: "Answer" }); /* P2e Task 5 fix round 1: a DecisionCard opens by its primary button */
  // end repolish Task 15
  await capLink.click();
  const capCard = page.getByRole("article", { name: "Budget cap reached question" });
  await expect(capCard.getByRole("button", { name: EXTEND })).toBeVisible();
  const capFacts = await card(capCard);
  const tgCap = await telegramQuestion(page.request, "cap reached");
  expect(tgCap.buttons).toEqual(capFacts.buttons);
  await checkPage(page, "cap question card", pages);
  await shot(page, "m4r-cap-card");
  const extended = page.waitForResponse(
    (r) => r.request().method() === "POST" && /\/api\/questions\/[^/]+\/answer$/.test(r.url()),
  );
  await capCard.getByRole("button", { name: EXTEND }).click();
  expect((await extended).status()).toBe(200);
  await expect(capCard.getByText(/^Answered by /)).toBeVisible();
  const after = await control(page.request, "/_test/extended", {});
  steps.push({ step: "6 the cap card; Extend by 50% restarts", capped, card: capFacts, telegram: tgCap, after });

  // 7. The Health card after Extend: the extended token cap.
  await capCard.getByRole("link", { name: "Queue answers 409" }).click();
  await details(page); // P2e Task 4
  await expect(region.getByText(/extended by 1\.0M/)).toBeVisible();
  const final = await health(page);
  await checkPage(page, "task page after Extend", pages);
  steps.push({ step: "7 the Health card shows the extended cap", bars: final.bars, meters: final.meters, notes: final.notes });

  steps.push({ step: "8 the answers sent, every page fits the phone", answers, pages, dialogs });
  const result = await control(page.request, "/_test/finish", { steps });
  expect(
    result.match,
    `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`,
  ).toBe(true);
});

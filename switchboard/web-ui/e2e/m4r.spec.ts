import { existsSync } from "node:fs";
import { type APIRequestContext, type Locator, type Page, chromium, expect, test } from "@playwright/test";
import { details } from "./taskPage"; // P2e Task 4
import { primary } from "./board"; // gate: Home is a board

// M4R Task 13, scenario 10 (M4R spec §15): the operator on a phone (390 px)
// meets a run that stalled twice, against the real daemon, run manager,
// heartbeat, stall policy and caps (tests/e2e/m4r_server.py on the M4R E2E
// harness). Fakes only at the edges: the agents, gh, the GitHub remote, the
// process probe, Telegram; time moves only when a control ticks the
// daemon's own tick loop on the scripted clock.
//
// 031 Task 14 review p2: the flow drove a delivery's build; Deliver is gone
// and the stall and cap questions stay for manual runs, so it drives a
// manual run. A manual run's Continue restarts from a checkpoint with no
// note (the dashboard offers the note only on a workflow step's retry), so
// the card is checked to offer none.
//
// The flow: the second-stall question card (the cause line, the one action
// that unblocks it first, the stall labels, the same labels Telegram got)
// -> Continue -> the task's Health card (bars against the caps, the stall
// list) and the run's heartbeat line -> a token cap -> the cap card (used
// of allowed, the top runs) -> Extend by 50% -> the Health card shows the
// extended cap. Every page is checked for horizontal overflow and for
// elements injected from agent text. Facts go to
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
const CONTINUE = "Continue (restart from checkpoint)";
const STOP = "Stop: the worktree is kept for you";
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
 * text. And whether an injected handler ran. */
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
  expect(found, `${name} rendered agent HTML`).toEqual(CLEAN);
  checks[name] = { overflow_px: px, injected: found };
}

async function shot(page: Page, name: string) {
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

/** A question card's visible facts: its title, its lines, its buttons in
 * order (and which one is primary), and whether it offers a retry note. */
async function card(article: Locator) {
  const buttons = article.locator(".actions button");
  return {
    title: await article.locator("header strong").innerText(),
    lines: await article.locator(".m4r-facts > p").allInnerTexts(),
    top_runs: await article.getByRole("list", { name: "Top runs by tokens" }).getByRole("listitem").allInnerTexts(),
    buttons: await buttons.allInnerTexts(),
    primary: await article.locator(".actions button.primary").allInnerTexts(),
    note_field: await article.getByLabel("Note for the retry (optional)").count(),
  };
}

/** The Health card as the operator reads it. */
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
  return {
    bars: await region.locator(".bar-row > p").allInnerTexts(),
    meters,
    notes: await region.locator(":scope > p.warn, :scope > p:has(> a)").allInnerTexts(),
    top_runs: await region.getByRole("list", { name: "Top runs by tokens" }).getByRole("listitem").allInnerTexts(),
    stalls,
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

test("M4R: second stall -> Continue -> Health -> cap -> Extend, on a phone (a manual run)", async ({ page }) => {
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

  // 1. The manual run stalls twice on the server: restarted once (quietly),
  //    then the one question. It waits on Home under Needs you as one
  //    "stuck" card.
  const world = await control(page.request, "/_test/second_stall", {});
  await page.goto("/app/");
  await nav.getByRole("link", { name: /^Inbox/ }).click(); // 086 T4
  const needsYou = page.getByRole("region", { name: "Needs you" });
  const stuckRows = needsYou.locator("li[data-task] > article.task-card");
  await expect(stuckRows).toHaveCount(1);
  const stallLink = primary(stuckRows);
  await expect(stallLink).toHaveText("Answer");
  await checkPage(page, "home with the stall question", pages);
  steps.push({
    step: "1 two stalls: Home lists one question",
    world,
    failures: await stuckRows.locator(".card-title, .card-step, .card-preview").allInnerTexts(),
  });

  // 2. The second-stall card: cause, the fix first, the stall labels, the
  //    same buttons as Telegram's; no retry note on a manual run.
  await stallLink.click();
  const stallCard = page.getByRole("article", { name: "Run stalled question" });
  await expect(stallCard.getByRole("button", { name: CONTINUE })).toBeVisible();
  const stallFacts = await card(stallCard);
  expect(stallFacts.buttons).toEqual([CONTINUE, STOP, "Back to the queue"]);
  expect(stallFacts.primary).toEqual([CONTINUE]);
  expect(stallFacts.note_field).toBe(0);
  const tgStall = await telegramQuestion(page.request, "stalled again");
  expect(tgStall.buttons).toEqual(stallFacts.buttons);
  await checkPage(page, "stall question card", pages);
  await shot(page, "m4r-stall-card");
  steps.push({ step: "2 the second-stall card reads the cause and the fix", card: stallFacts, telegram: tgStall });

  // 3. Continue: a fresh session from the checkpoint.
  const continued = page.waitForResponse(
    (r) => r.request().method() === "POST" && /\/api\/questions\/[^/]+\/answer$/.test(r.url()),
  );
  await stallCard.getByRole("button", { name: CONTINUE }).click();
  expect((await continued).status()).toBe(200);
  await expect(stallCard.getByText(/^Answered by /)).toBeVisible();
  const restart = await control(page.request, "/_test/continued", {});
  expect(restart.fresh_session && restart.checkpoint_in_prompt).toBe(true);
  steps.push({
    step: "3 Continue restarts the run from a checkpoint",
    answered: await stallCard.getByText(/^Answered by /).innerText(),
    restart,
  });

  // 4. The task's Health card: bars against the caps, the stalls.
  await page.goto(`/app/tasks/${world.task_id}`);
  await details(page); // P2e Task 4: Health and the runs are in Details
  const region = page.getByRole("region", { name: "Health" });
  await expect(region.getByRole("list", { name: "Stalls" }).getByRole("listitem")).toHaveCount(2);
  for (const summary of await region.locator("details > summary").all()) await summary.click();
  const before = await health(page);
  await checkPage(page, "task page with the Health card", pages);
  await region.scrollIntoViewIfNeeded();
  await shot(page, "m4r-health");
  steps.push({ step: "4 the Health card: bars, stalls", health: before });

  // 5. The continued run's heartbeat line.
  await page.getByRole("list", { name: "Runs" }).locator(`a[href$="/runs/${restart.run_id}"]`).click();
  await page.locator(".run-details > summary").click();
  const beat = page.getByLabel("Heartbeat");
  await expect(beat).toBeVisible();
  await checkPage(page, "run page with the heartbeat", pages);
  steps.push({ step: "5 the run page's heartbeat line", heartbeat: await beat.innerText() });

  // 6. The token cap: the cap card, Extend by 50%.
  const capped = await control(page.request, "/_test/cap", {});
  await nav.getByRole("link", { name: /^Inbox/ }).click(); // 086 T4
  await expect(stuckRows).toHaveCount(1);
  await expect(stuckRows.locator(".card-preview")).toContainText("reached its token cap");
  const capLink = primary(stuckRows);
  await expect(capLink).toHaveText("Answer");
  await capLink.click();
  const capCard = page.getByRole("article", { name: "Budget cap reached question" });
  await expect(capCard.getByRole("button", { name: EXTEND })).toBeVisible();
  const capFacts = await card(capCard);
  expect(capFacts.buttons).toEqual([EXTEND, STOP]);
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
  await page.goto(`/app/tasks/${world.task_id}`);
  await details(page);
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

// M4 final product (m4.spec.ts, 031 Task 14 review p2: moved here with its
// phone): a cap card naming files by path; a long path (no break
// opportunity) must wrap, not widen the phone. The card is a composed
// task's budget cap (a workflow failure question, so its unresolved
// findings and agent configuration paths render), served from a stub of
// GET /api/questions/{id} (no server state, no artifact facts).
test("M4: a cap card with long paths fits the phone", async ({ page }) => {
  const longPath = `src/${"very_long_directory_name_".repeat(8)}module/handler.py`;
  const question = {
    id: "q_wide",
    run_id: null,
    workflow_id: "wf_wide",
    step_id: null,
    task_id: "t_wide",
    task_title: `Wide paths ${"x".repeat(80)}`,
    kind: "failure",
    status: "pending",
    answer: null,
    answered_by: null,
    answered_via: null,
    answered_at: null,
    created_at: "2026-10-01T12:00:00+00:00",
    body: {
      compose: "budget",
      error_kind: "budget",
      detail: "Token cap reached: 2.2M of 2.0M tokens; its agents keep running until you answer.",
      cap: { kind: "tokens", used: 2_200_000, cap: 2_000_000 },
      budget: { tokens: { used: 2_200_000, cap: 2_000_000 }, cost_complete: true },
      extend: { kind: "tokens", amount: 1_000_000, percent: 50 },
      top_runs: [{ run_id: "r_1", step_kind: "build", runtime: "claude", account: "claude-a", tokens: 2_200_000 }],
      reached: "run",
      summary_plain: `The build agent edits ${longPath}.`,
      packets: [{ id: "P1", summary_plain: "Lock kept", file: longPath, line_start: 41 }],
      agent_config_paths: [`.claude/${"x".repeat(160)}.json`],
      actions: ["extend", "stop"],
    },
  };
  await page.route("**/api/questions/q_wide", (route) => route.fulfill({ json: question }));
  await page.goto("/app/questions/q_wide");
  const capCard = page.getByRole("article", { name: "Budget cap reached question" });
  await expect(capCard.getByText("Token cap reached: 2.2M of 2.0M tokens", { exact: false })).toBeVisible();
  const findings = page.getByRole("list", { name: "Unresolved findings" });
  await expect(findings.getByText(longPath, { exact: false })).toBeVisible();
  const px = await overflow(page);
  expect(px, "the cap card is wider than the phone").toBeLessThanOrEqual(0);
});

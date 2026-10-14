import { existsSync } from "node:fs";
import { type APIRequestContext, type Page, chromium, expect, test } from "@playwright/test";
import { closeDetails, details, openSteps } from "./taskPage"; // P2e Task 4

// M4L Task 15: an issue a teammate (Ana) labelled `switchboard` in Linear ->
// the inbox's "From Linear" item -> Start -> plan gate -> approve -> build,
// validation, review -> PR, with the Linear write-back rows on the task page.
// Phone width (390 px) throughout, against the real daemon, delivery engine,
// Linear intake and outbox (tests/e2e/m4l_server.py on the M4L E2E harness).
// Fakes only at the edges: Linear (FakeLinear, driven through
// /_test/linear/*), the agents (/_test/agent/*), the orchestrator's model,
// gh, the GitHub remote, the validation sandbox. The issue's title carries
// HTML on purpose: it must stay text everywhere. Every page is checked for
// horizontal overflow and injected elements. Facts go to
// tests/e2e/artifacts/m4l_browser.e2e.json through the server; screenshots
// and the trace stay in test-results/m4l/ (never compared). The flow waits
// on visible state only, never on sleeps.

type Step = { step: string } & Record<string, unknown>;

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

const SHOTS = "test-results/m4l";

// Linear text carrying HTML: every one of these must stay text. An
// `onerror` or a script that ran would set window.sbPwned.
const IMG = (who: string) => `<img src=x onerror="window.sbPwned='${who}'">`;
const SCRIPT = (who: string) => `<script>window.sbPwned='${who}'</script>`;
const TITLE = `Queueing a locked task ${IMG("title")} answers 202 ${SCRIPT("title")}`;
const DESCRIPTION = `POST /queue on a locked task should be a 409. ${IMG("description")}`;

const PLAN_MD = [
  "# Queue answers 409 for a locked task",
  "",
  "1. Return 409 from `queue_status` when the task is locked.",
  "2. Add a test for the locked and the unlocked case.",
  "",
].join("\n");

const QUEUE_PY = [
  "def queue_status(locked: bool) -> int:",
  '    """POST /queue on a runtime-locked task answers 409."""',
  "    return 409 if locked else 202",
  "",
].join("\n");
const QUEUE_TEST = [
  "from core.queue import queue_status",
  "",
  "",
  "def test_locked_task_is_409():",
  "    assert queue_status(True) == 409",
  "    assert queue_status(False) == 202",
  "",
].join("\n");

async function control(request: APIRequestContext, path: string, data?: unknown) {
  const response =
    data === undefined ? await request.get(path) : await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()} ${await response.text()}`).toBeTruthy();
  return response.json();
}

/** The page's horizontal overflow in px (0 when it fits the phone). */
const overflow = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

/** Elements the dashboard never renders itself: any of them came from
 * Linear or agent text. And whether an injected handler ran. */
const injected = (page: Page) =>
  page.evaluate(() => ({
    img: document.querySelectorAll("#root img").length,
    script: document.querySelectorAll("#root script").length,
    iframe: document.querySelectorAll("#root iframe").length,
    ran: (window as unknown as { sbPwned?: string }).sbPwned ?? null,
  }));

const CLEAN = { img: 0, script: 0, iframe: 0, ran: null };

/** Overflow and injection checks for the page on screen, by name. */
async function checkPage(page: Page, name: string, checks: Record<string, unknown>) {
  const px = await overflow(page);
  expect(px, `${name} is wider than the phone`).toBeLessThanOrEqual(0);
  const found = await injected(page);
  expect(found, `${name} rendered Linear or agent HTML`).toEqual(CLEAN);
  checks[name] = { overflow_px: px, injected: found };
}

/** A full-page screenshot from the top. Kept, never compared. */
async function shot(page: Page, name: string) {
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

/** A line without its trailing relative time (" · 1h ago", " · just now"). */
const noAgo = (text: string) => text.replace(/ · (?:[^·]* ago|just now|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)|\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec) \d{1,2})$/, "");

/** The Linear write-back rows on the task page ("comment: plan approved · succeeded"). */
const opRows = (page: Page) =>
  page.getByRole("list", { name: "Linear write-back" }).getByRole("listitem").locator("> span").allInnerTexts();

test("M4L: a teammate's Linear issue -> Start -> plan gate -> PR with write-backs", async ({
  page,
}) => {
  const steps: Step[] = [];
  const pages: Record<string, unknown> = {};
  const dialogs: string[] = [];
  page.on("dialog", (d) => {
    dialogs.push(d.message());
    void d.dismiss();
  });
  const nav = page.getByRole("navigation", { name: "Main" });

  // 1. Settings -> Linear: Poll now signs in with the key's user.
  await page.goto("/app/settings/connections");
  const card = page.getByRole("region", { name: "Linear", exact: true });
  await expect(card.getByRole("button", { name: "Poll now" })).toBeVisible();
  await card.getByRole("button", { name: "Poll now" }).click();
  await expect(card.getByText("Connected as Mustafa (Acme)")).toBeVisible();
  await expect(card.getByText(/^0 of \d+ Linear deliveries open$/)).toBeVisible();
  await checkPage(page, "settings", pages);
  await shot(page, "m4l-settings");
  steps.push({
    step: "1 Settings: Poll now signs in as the key's user",
    card: (await card.locator("> p").allInnerTexts()).filter((t) => !t.startsWith("Repositories")),
    deliveries: await card.locator("dd").nth(1).innerText(),
  });

  // 2. Ana labels an issue assigned to the operator; a poll puts it under
  //    "Needs you" live (no reload), waiting for Start.
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click(); // repolish Task 5
  await expect(page.getByRole("heading", { name: "Home", level: 1 }) /* P2e Task 5 */).toBeVisible();
  const issue = await control(page.request, "/_test/linear/issue", {
    title: TITLE,
    labelled_by: "ana",
    description: DESCRIPTION,
  });
  const polled = await control(page.request, "/_test/linear/poll", {});
  const needsYou = page.getByRole("region", { name: "Needs you" });
  const fromLinear = needsYou.getByRole("region", { name: "From Linear" });
  const item = fromLinear.getByRole("listitem").first();
  await expect(item.getByText(`${issue.identifier} labelled by Ana`)).toBeVisible();
  const start = item.getByRole("button", { name: `Start ${issue.identifier}` });
  await expect(start).toBeVisible();
  // The title (HTML on purpose) is shown as its literal text.
  await expect(item.locator(".linear-title")).toHaveText(TITLE);
  await checkPage(page, "inbox with the Linear item", pages);
  await shot(page, "m4l-inbox");
  steps.push({
    step: "2 a poll puts Ana's issue under Needs you, waiting for Start",
    issue,
    poll: polled,
    item: (await item.innerText()).split("\n").filter(Boolean),
    title_is_text: (await item.locator(".linear-title").innerText()) === TITLE,
  });

  // 3. Start admits it and opens the task; the planner hands in plan v1 and
  //    the gate waits under "Needs you".
  await start.click();
  await expect(page).toHaveURL(/\/app\/tasks\/[^/]+$/);
  const taskUrl = new URL(page.url()).pathname;
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(TITLE); // P2e Task 4: the page's one h1
  const heading = await page.getByRole("heading", { level: 1 }).innerText();
  await details(page); // P2e Task 4: the Linear block is in Details (a modal sheet on the phone)
  const badge = page.getByRole("region", { name: "Linear", exact: true });
  await expect(badge.getByText(`From Linear ${issue.identifier}`)).toBeVisible();
  await checkPage(page, "task page after Start", pages);
  const started = {
    heading,
    badge: await badge.locator("> p").first().innerText(),
  };
  await control(page.request, "/_test/agent/plan", {
    md: PLAN_MD,
    summary: "Answer 409 when a locked task is queued.",
    criteria: ["POST /queue answers 409 for a locked task"],
  });
  const gateState = await control(page.request, "/_test/agent/finish", {});
  await closeDetails(page); // P2e Task 4
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click(); // repolish Task 5
  const gateLink = needsYou.locator("li.decision-row .action-choices button.primary").first(); /* P2e Task 5 fix round 1: a DecisionCard opens by its primary button */
  await expect(gateLink).toBeVisible();
  // Started: the issue left the Linear list.
  await expect(fromLinear).toHaveCount(0);
  await checkPage(page, "inbox with the gate", pages);
  steps.push({
    step: "3 Start admits the issue; plan v1 waits at the gate under Needs you",
    task_page: { ...started, url_is_task: taskUrl.startsWith("/app/tasks/") },
    after_finish: gateState,
    needs_you: await needsYou.locator(".inbox-title, .action-title").allInnerTexts(), // repolish Task 15: row titles; P2e Task 5
    needs_you_detail: (await needsYou.getByRole("listitem").locator(".muted").allInnerTexts()).map(
      noAgo,
    ),
  });

  // 4. The gate names the issue; approve the plan; a pump sends the plan
  //    write-backs and the task page's Linear rows refresh.
  await gateLink.click();
  const gateCard = page.getByRole("article", { name: "Plan approval question" });
  const openPlan = gateCard.getByRole("link", { name: "Open the plan (v1)" });
  await expect(openPlan).toBeVisible();
  await checkPage(page, "plan gate question", pages);
  const gateCardText = (await gateCard.innerText()).split("\n").filter(Boolean);
  await openPlan.click();
  await expect(page.getByRole("heading", { name: "Plan v1" })).toBeVisible();
  const planBanner = page.getByRole("region", { name: "Linear", exact: true });
  const bar = page.getByRole("toolbar", { name: "Plan decision" });
  await expect(bar.getByRole("button", { name: "Approve" })).toBeEnabled();
  await checkPage(page, "plan v1", pages);
  // The plan page names the issue (the inbox gate shows the task's title).
  await expect(planBanner.getByText(`From Linear ${issue.identifier}`)).toBeVisible();
  const planLinear = await planBanner.innerText();
  await bar.getByRole("button", { name: "Approve" }).click();
  await expect(page.getByRole("toolbar", { name: "Plan decision" })).toHaveCount(0);
  await expect(page.locator("#plan-heading + p")).toContainText("Approved");
  await page.goto(taskUrl);
  await details(page); // P2e Task 4
  await expect(badge.getByText(`From Linear ${issue.identifier}`)).toBeVisible();
  // Nothing is sent before the pump (the daemon's Linear loop is off here).
  const ops = page.getByRole("list", { name: "Linear write-back" });
  await expect(ops).toHaveCount(0);
  const pumped1 = await control(page.request, "/_test/linear/pump", {});
  await expect(ops.getByText("comment: plan approved · succeeded")).toBeVisible();
  await expect(ops.getByText("state: plan approved · succeeded")).toBeVisible();
  await checkPage(page, "task page after the plan write-backs", pages);
  steps.push({
    step: "4 the gate names the issue; approved; the plan write-backs succeed",
    gate_card: gateCardText,
    plan_linear: planLinear,
    pump: pumped1,
    linear_rows: await opRows(page),
  });

  // 5. Build -> validation ✓ -> review approved -> PR; a pump sends the PR
  //    write-backs (attachment, comment, In Review).
  const rail = await openSteps(page); // P2e Task 4
  await expect(rail).toBeVisible();
  const build = await control(page.request, "/_test/agent/build", {
    files: { "core/queue.py": QUEUE_PY, "tests/test_queue.py": QUEUE_TEST },
    message: "queue: 409 for a runtime-locked task",
    summary: "Queueing a locked task answers 409; a test covers both cases.",
  });
  const afterBuild = await control(page.request, "/_test/agent/finish", {});
  await expect(rail.getByRole("heading", { name: "Review r1" })).toBeVisible();
  await expect(rail.locator("li.phase-validate").first().getByText("✓ 1/1")).toBeVisible();
  await control(page.request, "/_test/agent/review", {
    verdict: "approved",
    summary: "The change matches the plan.",
  });
  const afterReview = await control(page.request, "/_test/agent/finish", {});
  const pr = rail.getByRole("link", { name: "PR #1" });
  await expect(pr).toBeVisible();
  // The PR write-backs wait for the pump.
  await expect(ops.getByRole("listitem")).toHaveCount(2);
  const pumped2 = await control(page.request, "/_test/linear/pump", {});
  await expect(ops.getByText("attachment: pr opened · succeeded")).toBeVisible();
  await expect(ops.getByText("comment: pr opened · succeeded")).toBeVisible();
  await expect(ops.getByText("state: pr opened · succeeded")).toBeVisible();
  await checkPage(page, "task page delivered", pages);
  await shot(page, "m4l-task");
  steps.push({
    step: "5 build, validation, review approved -> PR #1; the PR write-backs succeed",
    build: { purpose: build.purpose },
    after_build: afterBuild,
    after_review: afterReview,
    headings: await rail.getByRole("heading").allInnerTexts(),
    pr: { text: await pr.innerText(), href: await pr.getAttribute("href") },
    pump: pumped2,
    linear_rows: await opRows(page),
    delivery: await page.locator("#delivery-heading").innerText(),
  });

  // 6. repolish Task 15: the inbox lists the delivery under "Ready to review"
  //    (Review opens the task page and its PR link); nothing from Linear waits.
  await closeDetails(page); // P2e Task 4
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click(); // repolish Task 5
  const delivered = page.getByRole("region", { name: "Ready" } /* P2e Task 5: Home's Ready */);
  // P2e Task 5: a watched PR is a ready row: its task, then the PR row
  const deliveryRow = delivered.locator("li.ready-row");
  await expect(deliveryRow).toHaveCount(1);
  await expect(needsYou.locator("li.inbox-row")).toHaveCount(0); // P2e Task 5
  await checkPage(page, "inbox delivered", pages);
  const readyTitles = await delivered.locator(".inbox-title, .ready-row > .task-row-title").allInnerTexts(); // P2e Task 5
  await deliveryRow.locator(".task-row-title") /* P2e Task 5 */.click();
  await page.waitForURL(/\/app\/tasks\/t_/); // P2e Task 5: Home's h1 must not stand in for the task page's
  await page.getByRole("button", { name: "Details", exact: true }).or(page.getByRole("region", { name: "Details" })).first().waitFor();
  await expect((await openSteps(page)).getByRole("link", { name: "PR #1" })).toBeVisible(); // P2e Task 4
  steps.push({
    step: "6 the inbox lists the PR under Ready to review; Review opens it",
    ready_to_review: readyTitles,
  });
  // end repolish Task 15

  steps.push({ step: "7 every page fits the phone and kept Linear HTML as text", pages, dialogs });
  const result = await control(page.request, "/_test/finish", { steps });
  expect(
    result.match,
    `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`,
  ).toBe(true);
});

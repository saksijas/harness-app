import { existsSync } from "node:fs";
import { type APIRequestContext, type Page, chromium, expect, test } from "@playwright/test";
import { closeDetails, details, openSteps } from "./taskPage"; // P2e Task 4

// M5 Task 16: the LangGraph position on the task page, in the browser, against
// the real daemon, delivery engine and LangGraph executor
// (tests/e2e/m5_server.py: M4's World with executor="langgraph", the real
// graph saves file). Fakes only at the edges: the agents (driven through
// /_test/agent/*), the orchestrator's model, gh, the GitHub remote, the
// validation sandbox. The operator asks for a delivery in the dashboard chat;
// the plan gate is approved on the phone (390 px); the build is validated and
// the review starts. On the desktop (1280 px) the task page shows the chip and
// the opened graph panel (m5-graph.png) and Settings the acceptance table.
// Back on the phone neither widens the page, and a long id or reason (the
// API's real answers made longer) wraps. The review is approved: the chip
// reads "finished", the panel keeps no live node, the PR is in the timeline
// and in the inbox's "Ready to review" section.
//
// Failure modes, written first (the server's docstring has the daemon side):
//  1. The delivery is not pinned to LangGraph: the chip says "Python", is
//     missing, or names another graph version; Settings shows "not started",
//     a failed or a missing acceptance check, or a different "new deliveries
//     get".
//  2. The page lags Core: the chip is not at `await_outcome` with the wait
//     "agent working" once the build is validated and the review runs; the
//     panel has no highlighted node, highlights two, or lacks the wait; the
//     graph is requested before the panel is opened (every Python page would
//     pay for it) or not at all when it is.
//  3. The graph acts on its own: a second run for a step, a second candidate,
//     push or PR, a second Telegram message, a divergence between the save
//     and Core (the artifact's server facts).
//  4. Text from the agent (HTML in the plan, its summary, the build and review
//     summaries) becomes elements or reaches the chip, the panel or Settings.
//  5. The phone page grows wider than the screen: with the panel open, on
//     Settings, or with a very long id, version or wait reason that has no
//     place to break.
//  6. The finish does not show: the chip does not read "finished", the panel
//     keeps a live node, the PR is missing from the timeline or from the
//     inbox's "Ready to review".
//  7. (M5 final fix C, product review) The page words the position in jargon
//     or says the wait more than once: the chip reads "at await_outcome ·
//     waiting: agent working" (it reads "waiting for an outcome"); "agent
//     working" is written by the chip or the panel as well as the timeline's
//     own line (once on the page); the current node lists itself as `next`; a
//     graph save shows a full UUID; Settings reads "(setting)" (it reads
//     "(delivery.executor)").
// The flow waits on visible state only, never on sleeps. Facts go to
// tests/e2e/artifacts/m5_browser.e2e.json through the server; screenshots and
// the trace stay in test-results/m5/ (never compared).

type Step = { step: string } & Record<string, unknown>;

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

const SHOTS = "test-results/m5";
const PHONE = { width: 390, height: 844 };
const DESKTOP = { width: 1280, height: 900 };
const REQUEST = "deliver: make queueing a locked task a 409 in app";
const TITLE = "make queueing a locked task a 409 in app";
const GRAPH_URL = /\/api\/workflows\/[^/?]+\/graph(?:\?|$)/;
const TASK_URL = /\/api\/tasks\/[^/?]+(?:\?|$)/;
// M5 final fix C: a save reads as its first eight characters (the whole UUID is
// the title), so the unique-per-run part of a history line is " · <8 hex>".
const SAVE_ID = / · [0-9a-f]{8}$/;

// The chip once the build is validated and the review runs: the graph has
// ended its invocation paused at `await_outcome`. M5 final fix C: the chip says
// where it is in plain words; Core's wait ("agent working") is the timeline's
// own line, written once.
const CHIP_AT_REVIEW = "LangGraph · deliver/1 · waiting for an outcome";
const CHIP_DONE = "LangGraph · deliver/1 · finished";

// Agent text carrying HTML: every one of these must stay text. An `onerror`
// or a script that ran would set window.sbPwned.
const IMG = (who: string) => `<img src=x onerror="window.sbPwned='${who}'">`;
const SCRIPT = (who: string) => `<script>window.sbPwned='${who}'</script>`;
const PLAN_MD = [
  "# Queue answers 409 for a locked task",
  "",
  "1. Return 409 from `queue_status` when the task is locked.",
  "2. Add a test.",
  "",
  `The planner wrote ${IMG("plan")} and ${SCRIPT("plan")} literally.`,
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

// Very long values with no break opportunity: ids, a version and a reason.
const LONG_ID = `st_${"0123456789abcdef".repeat(12)}`;
const LONG_SAVE = `${"1f0abcde-".repeat(14)}end`;
const LONG_VERSION = `deliver/${"9".repeat(120)}`;
const LONG_REASON = `agent working ${"waiting_for_a_very_long_reason_".repeat(8)}`;

async function control(request: APIRequestContext, path: string, data?: unknown) {
  const response =
    data === undefined ? await request.get(path) : await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()} ${await response.text()}`).toBeTruthy();
  return response.json();
}

/** The page's horizontal overflow in px (0 when it fits the screen). */
const overflow = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

/** Elements the dashboard never renders itself: any of them came from agent
 * text. And whether an injected handler ran. */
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
  expect(px, `${name} is wider than the screen`).toBeLessThanOrEqual(0);
  const found = await injected(page);
  expect(found, `${name} rendered agent HTML`).toEqual(CLEAN);
  checks[name] = { overflow_px: px, injected: found };
}

/** A full-page screenshot from the top. Kept, never compared. */
async function shot(page: Page, name: string) {
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

/** A line without its trailing relative time (" · 1h ago", " · just now"). */
// repolish C33 fix round 1: also Task 7's relativeTime past a day (a weekday, or "Oct 5")
const noAgo = (text: string) =>
  text.replace(/ · (?:[^·]* ago|just now|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)|[A-Z][a-z]{2} \d{1,2})$/, "");
// end repolish C33 fix round 1

// repolish Task 15: one Inbox list; an empty section is not drawn.
/** The row titles of one inbox section ([] when the section is not shown). */
async function group(page: Page, name: string): Promise<string[]> {
  // P2e Task 5: Home's Ready lists a watched PR as a ready row (the task title)
  return page.getByRole("region", { name }).locator(".inbox-title, .action-title, .ready-row > .task-row-title").allInnerTexts();
}
// end repolish Task 15

test("M5: chat -> approved plan -> the LangGraph position on the task page -> finished", async ({
  page,
}) => {
  const steps: Step[] = [];
  const pages: Record<string, unknown> = {};
  const dialogs: string[] = [];
  const graphRequests: string[] = [];
  const executorRequests: string[] = [];
  page.on("dialog", (d) => {
    dialogs.push(d.message());
    void d.dismiss();
  });
  page.on("request", (r) => {
    if (GRAPH_URL.test(r.url())) graphRequests.push(r.url());
    if (/\/api\/executor(?:\?|$)/.test(r.url())) executorRequests.push(r.url());
  });
  const nav = page.getByRole("navigation", { name: "Main" });
  await page.setViewportSize(PHONE);

  // 1. The operator asks for the work in the dashboard chat; the scripted
  //    model calls create_delivery and answers; the plan step starts.
  await page.goto("/app/chat"); // P2e Task 5: Chat moved to /chat
  await expect(page.getByRole("heading", { name: "Orchestrator" })).toBeVisible();
  await page.getByLabel("Message to the orchestrator").fill(REQUEST);
  await page.getByRole("button", { name: "Send" }).click();
  const conversation = page.getByRole("list", { name: "Conversation" });
  await expect(conversation.getByText(/^Started the delivery\./)).toBeVisible();
  // Chat UI: the newest message and the docked composer are both on screen.
  await expect(conversation.getByText(/^Started the delivery\./)).toBeInViewport();
  await expect(page.getByLabel("Message to the orchestrator")).toBeInViewport();
  await checkPage(page, "chat", pages);
  steps.push({
    step: "1 the chat request starts a delivery and the orchestrator answers",
    conversation: await conversation.locator(".msg-text").allInnerTexts(), // chat UI: the message text
  });

  // 2. The planner hands in plan v1 (HTML in its text); the gate waits under
  //    "Needs you" live.
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click(); // repolish Task 5
  await expect(page.getByRole("heading", { name: "Home", level: 1 }) /* P2e Task 5 */).toBeVisible();
  await control(page.request, "/_test/agent/plan", {
    md: PLAN_MD,
    summary: `Answer 409 when a locked task is queued. ${IMG("plan-summary")}`,
    criteria: ["POST /queue answers 409 for a locked task"],
  });
  const gateState = await control(page.request, "/_test/agent/finish", {});
  const needsYou = page.getByRole("region", { name: "Needs you" });
  const gateLink = needsYou.locator("li.decision-row .action-choices button.primary").first(); /* P2e Task 5 fix round 1: a DecisionCard opens by its primary button */
  await expect(gateLink).toBeVisible();
  await expect(needsYou.getByText("Make queueing a locked…", { exact: false })).toBeVisible(); // repolish Task 15: the task's short title
  await checkPage(page, "inbox with the gate", pages);
  steps.push({
    step: "2 plan v1 is handed in and the gate waits under Needs you",
    after_finish: gateState,
    needs_you: await group(page, "Needs you"),
    needs_you_detail: (await needsYou.getByRole("listitem").locator(".muted").allInnerTexts()).map(
      noAgo,
    ),
  });

  // 3. The plan page on the phone: Markdown as text, the bar on screen;
  //    Approve.
  await gateLink.click();
  const gateCard = page.getByRole("article", { name: "Plan approval question" });
  const openPlan = gateCard.getByRole("link", { name: "Open the plan (v1)" });
  await expect(openPlan).toBeVisible();
  await openPlan.click();
  await expect(page.getByRole("heading", { name: "Plan v1" })).toBeVisible();
  await expect(page.locator(".markdown")).toContainText("onerror=");
  const bar = page.getByRole("toolbar", { name: "Plan decision" });
  await expect(bar.getByRole("button", { name: "Approve" })).toBeEnabled();
  const barBox = await bar.boundingBox();
  const barOnScreen =
    barBox !== null &&
    barBox.x >= 0 &&
    barBox.x + barBox.width <= PHONE.width &&
    barBox.y >= 0 &&
    barBox.y + barBox.height <= PHONE.height;
  expect(barOnScreen, "the plan's bottom bar is off screen").toBe(true);
  await checkPage(page, "plan v1", pages);
  const approved = page.waitForResponse(
    (r) => r.request().method() === "POST" && /\/api\/questions\/[^/]+\/answer$/.test(r.url()),
  );
  await bar.getByRole("button", { name: "Approve" }).click();
  expect((await approved).status()).toBe(200);
  await expect(page.getByRole("toolbar", { name: "Plan decision" })).toHaveCount(0);
  await expect(page.locator("#plan-heading + p")).toContainText("Approved");
  steps.push({
    step: "3 the plan renders as text; v1 approved on the phone",
    bar_on_screen: barOnScreen,
    approved_meta: (await page.locator("#plan-heading + p").innerText()).replace(
      / · [0-9a-f]{12}$/,
      "",
    ),
  });

  // 4. Build #1 -> Candidate c1 -> Validation ✓ -> Review r1 starts: the
  //    task page fills live.
  await page.getByRole("link", { name: TITLE }).first().click();
  const rail = await openSteps(page); // P2e Task 4: every step, the chip and the graph are in Details
  await expect(rail).toBeVisible();
  const taskUrl = page.url();
  const build1 = await control(page.request, "/_test/agent/build", {
    files: { "core/queue.py": QUEUE_PY, "tests/test_queue.py": QUEUE_TEST },
    message: "queue: 409 for a runtime-locked task",
    summary: `Queueing a locked task answers 409; a test covers it. ${SCRIPT("build")}`,
  });
  const afterBuild = await control(page.request, "/_test/agent/finish", {});
  await expect(rail.getByRole("heading", { name: "Candidate c1" })).toBeVisible();
  await expect(rail.getByRole("heading", { name: "Review r1" })).toBeVisible();
  const validation = rail.locator("li.phase-validate").first();
  await expect(validation.getByText("✓ 1/1")).toBeVisible();
  steps.push({
    step: "4 build #1 -> candidate c1 -> validation ✓ -> review r1 starts",
    build: { purpose: build1.purpose },
    after_finish: afterBuild,
    headings: await rail.getByRole("heading").allInnerTexts(),
    validation: await validation.locator("p").allInnerTexts(),
  });

  // 5. The desktop task page: the chip (read from the delivery, no request of
  //    its own), then the panel (one request, made when it opens).
  await page.setViewportSize(DESKTOP);
  const chip = page.locator(".executor-line .executor-chip");
  await expect(chip).toHaveCount(1);
  await expect(chip).toHaveText(CHIP_AT_REVIEW);
  expect(graphRequests, "the graph was requested before the panel was opened").toEqual([]);
  const panel = page.getByRole("region", { name: "Graph" });
  await expect(panel.getByRole("button", { name: "Show graph" })).toHaveAttribute(
    "aria-expanded",
    "false",
  );
  await panel.getByRole("button", { name: "Show graph" }).click();
  const nodes = panel.getByRole("list", { name: "Graph nodes" });
  await expect(nodes).toBeVisible();
  const current = nodes.locator("li[aria-current='step']");
  await expect(current).toHaveCount(1);
  await expect(current.locator(".node-name")).toHaveText("await_outcome");
  // M5 final fix C: the wait is written once, on the timeline's own line; the
  // chip and the panel do not repeat it, and the current node is not its own next.
  await expect(page.getByText("agent working"), "the wait is written more than once").toHaveCount(1);
  await expect(page.locator("p.waiting", { hasText: "Waiting: agent working" })).toHaveCount(1);
  await expect(current).not.toContainText("agent working");
  await expect(current).not.toContainText("next:");
  await expect(chip).not.toContainText("agent working");
  await expect(chip).not.toContainText("await_outcome");
  // end M5 final fix C
  expect(graphRequests.length, "opening the panel makes its request").toBeGreaterThanOrEqual(1);
  const history = panel.getByRole("list", { name: "Recent graph saves" });
  await expect(history.getByRole("listitem").first()).toBeVisible();
  await checkPage(page, "task page desktop, panel open", pages);
  await shot(page, "m5-graph");
  const panelText = await panel.innerText();
  for (const canary of ["onerror", "sbPwned", "<img", "<script"]) {
    expect(panelText, `agent text (${canary}) reached the graph panel`).not.toContain(canary);
    expect(await chip.innerText(), `agent text (${canary}) reached the chip`).not.toContain(
      canary,
    );
  }
  steps.push({
    step: "5 the chip and the opened panel show the graph paused at await_outcome",
    chip: await chip.innerText(),
    graph_requested_before_open: 0,
    graph_name: await panel.locator(".graph-body > p").first().innerText(),
    nodes: await nodes.locator(".node-name").allInnerTexts(),
    current: await current.locator(".node-name").innerText(),
    current_line: (await current.innerText()).split("\n").filter(Boolean),
    // The newest saves first; the save ids (unique per run) are not facts.
    history: (await history.getByRole("listitem").allInnerTexts()).map((t) =>
      t.replace(SAVE_ID, " · <save>"),
    ),
    waiting_line: await page.locator("p.waiting").first().innerText(),
    agent_working_written: await page.getByText("agent working").count(), // M5 final fix C
  });

  // 6. Settings (desktop): the acceptance that admitted the delivery, every
  //    check passed.
  await nav.getByRole("link", { name: "Settings" }).click();
  // repolish Task 21: the executor is on the Advanced page.
  await page.getByRole("navigation", { name: "Settings" }).getByRole("link", { name: "Advanced" }).click();
  await page.getByText("You probably don't need this").click(); // P2e Task 9: Advanced is folded
  const executorSection = page.getByRole("region", { name: "Workflow engine" });
  await expect(executorSection).toBeVisible();
  const table = executorSection.getByRole("table", { name: "Acceptance checks" });
  await expect(table).toBeVisible();
  const rows = await table.getByRole("row").evaluateAll((trs) =>
    trs
      .slice(1)
      .map((tr) => [
        (tr.querySelector("[data-label=Check]") as HTMLElement).innerText,
        (tr.querySelector("[data-label=Result]") as HTMLElement).innerText,
      ]),
  );
  expect(rows.length, "no acceptance check on Settings").toBeGreaterThan(0);
  expect(
    rows.filter(([, result]) => result !== "pass"),
    "an acceptance check did not pass",
  ).toEqual([]);
  await expect(executorSection.getByText("Acceptance: not started")).toHaveCount(0);
  const facts = await executorSection.locator("dl.facts > div").evaluateAll((divs) =>
    divs.map((d) => [
      (d.querySelector("dt") as HTMLElement).innerText,
      (d.querySelector("dd") as HTMLElement).innerText,
    ]),
  );
  await checkPage(page, "settings desktop", pages);
  steps.push({
    step: "6 Settings shows the acceptance table, every check passed",
    acceptance: rows,
    // The graph saves file size changes with every save: not a fact here.
    facts: facts.filter(([name]) => name !== "Graph saves file"),
    executor_requests: executorRequests.length >= 1,
  });

  // 7. The phone: the panel and Settings fit; a long id, version and wait
  //    reason (the API's real answers made longer) wrap.
  await page.setViewportSize(PHONE);
  // The shell switches layout on a matchMedia change, a frame after the resize:
  // measure the phone layout, not the desktop one at 390 px (Task 21 made
  // Settings' layout depend on it). // repolish fix m4b-m5
  await expect(page.locator(".shell-phone")).toBeVisible();
  await checkPage(page, "settings phone", pages);
  await page.goto(taskUrl);
  await details(page); // P2e Task 4
  const phonePanel = page.getByRole("region", { name: "Graph" });
  await phonePanel.getByRole("button", { name: "Show graph" }).click();
  await expect(phonePanel.getByRole("list", { name: "Graph nodes" })).toBeVisible();
  await expect(phonePanel.locator("li[aria-current='step']")).toHaveCount(1);
  await checkPage(page, "task page phone, panel open", pages);
  await shot(page, "m5-graph-phone");
  const phoneChip = await page.locator(".executor-line .executor-chip").innerText();

  await page.route(TASK_URL, async (route) => {
    const real = await route.fetch();
    const body = await real.json();
    const exec = body.delivery?.executor;
    if (exec) {
      exec.version = LONG_VERSION;
      exec.waiting_on = { ...exec.waiting_on, reason: LONG_REASON, step_id: LONG_ID };
    }
    // M5 final fix C: the wait is written once now, on the timeline's own line:
    // that is where a long reason must wrap.
    if (body.delivery?.open_step) body.delivery.waiting_reason = LONG_REASON;
    await route.fulfill({ status: real.status(), contentType: "application/json", json: body });
  });
  await page.route(GRAPH_URL, async (route) => {
    const real = await route.fetch();
    const body = await real.json();
    body.graph = LONG_VERSION;
    body.position.version = LONG_VERSION;
    body.position.waiting_on = { ...body.position.waiting_on, reason: LONG_REASON };
    body.nodes.push({ name: LONG_ID, kind: "phase", edges: [] });
    body.position.next = [LONG_ID, LONG_SAVE];
    body.history.unshift({ node: LONG_ID, step_id: LONG_ID, save_id: LONG_SAVE, next: [LONG_ID] });
    await route.fulfill({ status: real.status(), contentType: "application/json", json: body });
  });
  await page.goto(taskUrl);
  await details(page); // P2e Task 4
  const longChip = page.locator(".executor-line .executor-chip");
  await expect(longChip).toContainText(LONG_VERSION);
  const longPanel = page.getByRole("region", { name: "Graph" });
  await longPanel.getByRole("button", { name: "Show graph" }).click();
  // M5 final fix C: a save reads as its first eight characters; the title has
  // the whole (very long) id.
  const longHistory = longPanel.getByRole("list", { name: "Recent graph saves" });
  await expect(longHistory.getByText("1f0abcde", { exact: true })).toBeVisible();
  await expect(longHistory.locator(`[title="${LONG_SAVE}"]`)).toHaveCount(1);
  await expect(page.locator("p.waiting", { hasText: LONG_REASON })).toBeVisible();
  // end M5 final fix C
  await expect(longPanel.getByRole("list", { name: "Graph nodes" }).locator(".node-name").last()).toHaveText(
    LONG_ID,
  );
  await checkPage(page, "task page phone, long ids", pages);
  await shot(page, "m5-graph-long-ids");
  await page.unroute(TASK_URL);
  await page.unroute(GRAPH_URL);
  steps.push({
    step: "7 on the phone the panel and Settings fit, and long ids wrap",
    chip: phoneChip,
    long_chip_has_the_long_version: (await longChip.innerText()).includes(LONG_VERSION),
  });

  // 8. The review is approved while the operator watches the task page with
  //    the panel open: the chip reads "finished", no node stays live, the PR
  //    lands in the timeline.
  await page.goto(taskUrl);
  await openSteps(page); // P2e Task 4
  await page.getByRole("region", { name: "Graph" }).getByRole("button", { name: "Show graph" }).click();
  await expect(page.getByRole("region", { name: "Graph" }).locator("li[aria-current='step']")).toHaveCount(1);
  await control(page.request, "/_test/agent/review", {
    verdict: "approved",
    summary: `The change matches the plan. ${IMG("verdict")}`,
  });
  const afterReview = await control(page.request, "/_test/agent/finish", {});
  await expect(page.locator(".executor-line .executor-chip")).toHaveText(CHIP_DONE);
  const prHeading = rail.getByRole("link", { name: "PR #1" });
  await expect(prHeading).toBeVisible();
  await expect(rail.locator("li.phase-pr").getByText("ready for review")).toBeVisible();
  const done = page.getByRole("region", { name: "Graph" });
  await expect(done.locator("li[aria-current='step']")).toHaveCount(1);
  await expect(done.locator("li[aria-current='step'] .node-name")).toHaveText("finished");
  await expect(done.locator(".waiting")).toHaveCount(0);
  await checkPage(page, "task page delivered", pages);
  await shot(page, "m5-finished");
  steps.push({
    step: "8 the review is approved: the chip reads finished, the PR is in the timeline",
    after_finish: afterReview,
    chip: await page.locator(".executor-line .executor-chip").innerText(),
    current: await done.locator("li[aria-current='step'] .node-name").allInnerTexts(),
    delivery: await page.locator("#delivery-heading").innerText(),
    pr: {
      text: await prHeading.innerText(),
      href: await prHeading.getAttribute("href"),
      badges: await rail.locator("li.phase-pr .badge").allInnerTexts(),
    },
  });

  // 9. repolish Task 15: the inbox lists the delivery under "Ready to review"
  //    (one row; no idle runs or stack reviews here); Review opens the task
  //    page, which carries the PR link.
  await closeDetails(page); // P2e Task 4
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click(); // repolish Task 5
  const delivered = page.getByRole("region", { name: "Ready" } /* P2e Task 5: Home's Ready */);
  // P2e Task 5: a watched PR is a ready row: its task, then the PR row
  const deliveryRow = delivered.locator("li.ready-row");
  await expect(deliveryRow).toHaveCount(1);
  // The sections read only once the inbox has loaded (a "Loading…" line is not a fact).
  await expect(page.getByText("Loading…")).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Needs you" }).locator("li.inbox-row")).toHaveCount(0); // P2e Task 5
  await checkPage(page, "inbox delivered", pages);
  // fix round 1: the row's detail carries the PR's state again
  await expect(deliveryRow.getByTestId("pr-row").locator(".pr-state")).toHaveText("Open"); // P2e Task 5: the PR row says its state
  const deliveryHref = await deliveryRow.locator(".task-row-title") /* P2e Task 5 */.getAttribute("href");
  const readyTitles = await group(page, "Ready") /* P2e Task 5 */;
  const needsYouOnInbox = await group(page, "Needs you"); // fix round 1: read on the inbox
  const prLine = noAgo((await deliveryRow.getByTestId("pr-row").innerText()).replace(/\s+/g, " ").trim()) /* P2e Task 5 */;
  await deliveryRow.locator(".task-row-title") /* P2e Task 5 */.click();
  await page.waitForURL(/\/app\/tasks\/t_/); // P2e Task 5: Home's h1 must not stand in for the task page's
  await page.getByRole("button", { name: "Details", exact: true }).or(page.getByRole("region", { name: "Details" })).first().waitFor();
  await openSteps(page); // P2e Task 4
  const prLink = rail.getByRole("link", { name: "PR #1" });
  await expect(prLink).toBeVisible();
  steps.push({
    step: "9 the inbox lists the PR under Ready to review; Review opens it",
    needs_you: needsYouOnInbox,
    ready_to_review: readyTitles,
    delivery_href_is_task: (deliveryHref ?? "").startsWith("/app/tasks/"),
    pr_href: await prLink.getAttribute("href"),
    pr_line: prLine,
  });
  // end repolish Task 15

  steps.push({
    step: "10 every page fits the screen and kept agent HTML as text",
    pages,
    dialogs,
    graph_requested_after_open: graphRequests.length >= 1,
  });
  const result = await control(page.request, "/_test/finish", { steps });
  expect(
    result.match,
    `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`,
  ).toBe(true);
});

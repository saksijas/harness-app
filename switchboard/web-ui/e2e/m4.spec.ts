import { existsSync } from "node:fs";
import { type APIRequestContext, type Page, chromium, expect, test } from "@playwright/test";
import { closeDetails, openSteps } from "./taskPage"; // P2e Task 4

// M4 Task 24: conversation -> approved plan -> reviewed PR, in the browser at
// phone width (390 px), against the real daemon and delivery engine
// (tests/e2e/m4_server.py on the M4 E2E harness). Fakes only at the edges:
// the agents (driven through /_test/agent/*), the orchestrator's model, gh,
// the GitHub remote, the validation sandbox. The operator chats a request,
// the plan gate appears, the operator edits and approves the plan; build,
// freeze, validation, review r1 (two packets), the correction, review r2
// (approved) and publication run; the task page shows the timeline and the
// PR, the inbox lists the PR under "Ready to review". Every page is checked for
// horizontal overflow and for elements injected from agent text. Facts go to
// tests/e2e/artifacts/m4_browser.e2e.json through the server; screenshots
// and the trace stay in test-results/m4/ (never compared). The flow waits
// on visible state only, never on sleeps.

type Step = { step: string } & Record<string, unknown>;

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

const SHOTS = "test-results/m4";
const REQUEST = "deliver: make queueing a locked task a 409 in app";
const TITLE = "make queueing a locked task a 409 in app";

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
const EDITED_LINE = "2. Add a test for the locked and the unlocked case.";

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

/** Elements the dashboard never renders itself: any of them came from agent
 * or repo text. And whether an injected handler ran. */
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
  expect(found, `${name} rendered agent HTML`).toEqual(CLEAN);
  checks[name] = { overflow_px: px, injected: found };
}

/** A full-page screenshot from the top (a sticky header captured mid-scroll
 * would land in the middle of the image). Kept, never compared. */
async function shot(page: Page, name: string) {
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

/** A line without its trailing relative time (" · 1h ago", " · just now"). */
const noAgo = (text: string) => text.replace(/ · (?:[^·]* ago|just now|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)|\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec) \d{1,2})$/, "");

// repolish Task 15: one Inbox list; an empty section is not drawn.
/** The row titles of one inbox section ([] when the section is not shown). */
async function group(page: Page, name: string): Promise<string[]> {
  // P2e Task 5: Home's Ready lists a watched PR as a ready row (the task title)
  return page.getByRole("region", { name }).locator(".inbox-title, .action-title, .ready-row > .task-row-title").allInnerTexts();
}
// end repolish Task 15

test("M4: chat -> plan gate -> edit + approve -> reviewed PR", async ({ page }) => {
  const steps: Step[] = [];
  const pages: Record<string, unknown> = {};
  const dialogs: string[] = [];
  page.on("dialog", (d) => {
    dialogs.push(d.message());
    void d.dismiss();
  });
  const nav = page.getByRole("navigation", { name: "Main" });

  // 1. The operator asks for the work in the dashboard chat; the scripted
  //    model calls create_delivery and answers; the plan step starts.
  await page.goto("/app/chat"); // P2e Task 5: Chat moved to /chat
  await expect(page.getByRole("heading", { name: "Orchestrator" })).toBeVisible();
  await page.getByLabel("Message to the orchestrator").fill(REQUEST);
  await page.getByRole("button", { name: "Send" }).click();
  const conversation = page.getByRole("list", { name: "Conversation" });
  await expect(conversation.getByText(/^Started the delivery\./)).toBeVisible();
  // Chat UI: the newest message and the docked composer are both on screen,
  // and only the thread scrolls (the page itself does not).
  await expect(conversation.getByText(/^Started the delivery\./)).toBeInViewport();
  await expect(page.getByLabel("Message to the orchestrator")).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollHeight - innerHeight)).toBeLessThanOrEqual(1);
  // repolish fix-m4-scroll: the offline banner and the crew row together must
  // not scroll the document either (the stream is down, a run is working).
  await page.route("**/api/events/stream", (route) => route.abort());
  await page.reload();
  await expect(page.locator(".conn-banner")).toBeVisible();
  await expect(page.locator(".crew-row")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollHeight - innerHeight)).toBeLessThanOrEqual(0);
  await page.unroute("**/api/events/stream");
  await page.reload();
  await expect(page.locator(".conn-banner")).toHaveCount(0);
  // end repolish fix-m4-scroll
  await checkPage(page, "chat", pages);
  steps.push({
    step: "1 the chat request starts a delivery and the orchestrator answers",
    conversation: await conversation.locator(".msg-text").allInnerTexts(), // chat UI: the message text
  });

  // 2. The planner hands in plan v1; the gate shows under "Needs you" live.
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
  await shot(page, "m4-plan-gate");
  steps.push({
    step: "2 plan v1 is handed in and the gate waits under Needs you",
    after_finish: gateState,
    needs_you: await group(page, "Needs you"),
    // The relative time ("1h ago") depends on the wall clock: dropped.
    needs_you_detail: (await needsYou.getByRole("listitem").locator(".muted").allInnerTexts()).map(
      noAgo,
    ),
  });

  // 3. The plan page: Markdown as text, the sticky bar on screen; Edit a
  //    line, Save (a new operator version), Approve that version.
  await gateLink.click();
  const gateCard = page.getByRole("article", { name: "Plan approval question" });
  const openPlan = gateCard.getByRole("link", { name: "Open the plan (v1)" });
  await expect(openPlan).toBeVisible();
  await checkPage(page, "plan gate question", pages);
  const gateCardText = (await gateCard.innerText()).split("\n").filter(Boolean);
  await openPlan.click();
  await expect(page.getByRole("heading", { name: "Plan v1" })).toBeVisible();
  const markdown = page.locator(".markdown");
  await expect(markdown).toContainText("onerror=");
  const bar = page.getByRole("toolbar", { name: "Plan decision" });
  await expect(bar.getByRole("button", { name: "Approve" })).toBeEnabled();
  const viewport = page.viewportSize() ?? { width: 0, height: 0 };
  const barBox = await bar.boundingBox();
  const barOnScreen =
    barBox !== null &&
    barBox.x >= 0 &&
    barBox.x + barBox.width <= viewport.width &&
    barBox.y >= 0 &&
    barBox.y + barBox.height <= viewport.height;
  expect(barOnScreen, "the plan's bottom bar is off screen").toBe(true);
  await checkPage(page, "plan v1", pages);
  const v1Text = await markdown.innerText();
  const v1Meta = await page.locator("#plan-heading + p").innerText();
  await bar.getByRole("button", { name: "Edit" }).click();
  const editor = page.getByRole("textbox", { name: "Plan Markdown" });
  await expect(editor).toBeVisible();
  await checkPage(page, "plan editor", pages);
  const original = await editor.inputValue();
  expect(original).toContain("2. Add a test.");
  await editor.fill(original.replace("2. Add a test.", EDITED_LINE));
  await page.getByRole("region", { name: "Edit the plan" }).getByRole("button", { name: "Save" }).click();
  await expect(page.getByRole("heading", { name: "Plan v2" })).toBeVisible();
  await expect(markdown).toContainText(EDITED_LINE.slice(3));
  await expect(bar.getByRole("button", { name: "Approve" })).toBeEnabled();
  await checkPage(page, "plan v2", pages);
  const v2Meta = await page.locator("#plan-heading + p").innerText();
  const approved = page.waitForResponse(
    (r) => r.request().method() === "POST" && /\/api\/questions\/[^/]+\/answer$/.test(r.url()),
  );
  await bar.getByRole("button", { name: "Approve" }).click();
  const approveResponse = await approved;
  expect(approveResponse.status()).toBe(200);
  const approveBody = JSON.parse(approveResponse.request().postData() ?? "{}");
  await expect(page.getByRole("toolbar", { name: "Plan decision" })).toHaveCount(0);
  await expect(page.locator("#plan-heading + p")).toContainText("Approved");
  steps.push({
    step: "3 the plan renders as text; edited to v2 and v2 approved",
    gate_card: gateCardText,
    v1_meta: v1Meta.replace(/ · [0-9a-f]{12}$/, ""),
    v1_lines: v1Text.split("\n").filter(Boolean),
    bar_on_screen: barOnScreen,
    edited_line: EDITED_LINE,
    v2_meta: v2Meta.replace(/ · [0-9a-f]{12}$/, ""),
    approve_answer: { action: approveBody.answer?.action, names_a_version: Boolean(approveBody.answer?.plan_output_id) },
    approved_meta: (await page.locator("#plan-heading + p").innerText()).replace(/ · [0-9a-f]{12}$/, ""),
  });

  // 4. Build #1 -> Candidate c1 -> Validation ✓ -> Review r1 starts; the
  //    task page fills live.
  await page.getByRole("link", { name: TITLE }).first().click();
  const rail = await openSteps(page); // P2e Task 4: every step is in Details
  await expect(rail).toBeVisible();
  const build1 = await control(page.request, "/_test/agent/build", {
    files: { "core/queue.py": QUEUE_PY, "tests/test_queue.py": QUEUE_TEST },
    message: "queue: 409 for a runtime-locked task",
    summary: `Queueing a locked task answers 409; a test covers it. ${SCRIPT("build")}`,
  });
  const afterBuild = await control(page.request, "/_test/agent/finish", {});
  await expect(rail.getByRole("heading", { name: "Candidate c1" })).toBeVisible();
  await expect(rail.getByRole("heading", { name: "Review r1" })).toBeVisible();
  const validation1 = rail.locator("li.phase-validate").first();
  await expect(validation1.getByText("✓ 1/1")).toBeVisible();
  await checkPage(page, "task page at review r1", pages);
  steps.push({
    step: "4 build #1 -> candidate c1 -> validation ✓ -> review r1 starts",
    build: { purpose: build1.purpose },
    after_finish: afterBuild,
    headings: await rail.getByRole("heading").allInnerTexts(),
    validation: await validation1.locator("p").allInnerTexts(),
  });

  // 5. Review r1: corrections required, two packets; cycle 1 of 5 and the
  //    correction build.
  await control(page.request, "/_test/agent/review", {
    verdict: "corrections_required",
    summary: `Two findings before this can merge. ${IMG("verdict")}`,
    packets: [
      ["p1", "core/queue.py", 3, 3, "An unlocked task must still answer 202."],
      ["p2", "tests/test_queue.py", 4, 6, `The test covers only one case. ${SCRIPT("packet")}`],
    ],
  });
  const afterR1 = await control(page.request, "/_test/agent/finish", {});
  await expect(rail.getByRole("heading", { name: "Build #2 (correction 1)" })).toBeVisible();
  await expect(page.getByText("cycle 1 of 5")).toBeVisible();
  const r1 = rail.locator("li.phase-review").first();
  const findings = r1.getByRole("list", { name: "Review findings" });
  await expect(findings.getByRole("listitem")).toHaveCount(2);
  await checkPage(page, "task page at the correction", pages);
  steps.push({
    step: "5 review r1 asks for corrections (two packets); correction build starts",
    after_finish: afterR1,
    cycle: await page.getByText(/^cycle \d+ of \d+/).innerText(),
    r1_badge: await r1.locator(".status-pill").first().innerText(), // P2e Task 3: the step state is a StatusPill
    r1_summary: await r1.evaluate((li) =>
      Array.from(li.querySelectorAll(":scope > p:not(.small)")).map((p) => (p as HTMLElement).innerText),
    ),
    packets: await findings.getByRole("listitem").evaluateAll((items) =>
      items.map((li) => [
        (li.querySelector(":scope > p") as HTMLElement | null)?.innerText ?? "",
        (li.querySelector(":scope > p.muted") as HTMLElement | null)?.innerText ?? "",
      ]),
    ),
  });

  // 6. The correction (both fixed) -> c2 -> validation ✓ -> review r2
  //    approved -> push + PR.
  await control(page.request, "/_test/agent/build", {
    files: { "core/queue.py": `${QUEUE_PY}\n\nUNLOCKED = 202\n`, "tests/test_queue.py": `${QUEUE_TEST}\n\ndef test_unlocked_is_202():\n    assert queue_status(False) == 202\n` },
    message: "queue: cover the unlocked case",
    summary: "Both findings fixed.",
    addressed: { p1: ["fixed", "kept 202 for unlocked"], p2: ["fixed", "added the unlocked test"] },
  });
  const afterBuild2 = await control(page.request, "/_test/agent/finish", {});
  await expect(rail.getByRole("heading", { name: "Review r2" })).toBeVisible();
  await control(page.request, "/_test/agent/review", {
    verdict: "approved",
    summary: "Both findings are resolved; the change matches the plan.",
    resolved: { p1: "202 kept", p2: "unlocked case tested" },
  });
  const afterR2 = await control(page.request, "/_test/agent/finish", {});
  const prHeading = rail.getByRole("link", { name: "PR #1" });
  await expect(prHeading).toBeVisible();
  await expect(rail.locator("li.phase-pr").getByText("ready for review")).toBeVisible();
  for (const summary of await rail.locator("details > summary").all()) await summary.click();
  await checkPage(page, "task page delivered", pages);
  await shot(page, "m4-timeline");
  const validations = await rail.locator("li.phase-validate > p.ok").allInnerTexts();
  const verdicts = await rail.locator("li.phase-review").evaluateAll((items) =>
    items.map((li) => [
      (li.querySelector("h4") as HTMLElement).innerText,
      (li.querySelector(".badge[class*=verdict-]") as HTMLElement | null)?.innerText ?? "",
      Array.from(li.querySelectorAll(":scope > p:not(.small)")).map((p) => (p as HTMLElement).innerText),
    ]),
  );
  steps.push({
    step: "6 correction -> c2 -> validation ✓ -> review r2 approved -> PR",
    after_build2: afterBuild2,
    after_r2: afterR2,
    headings: await rail.getByRole("heading").allInnerTexts(),
    validations,
    verdicts,
    addressed: await rail.getByRole("list", { name: "Addressed packets" }).allInnerTexts(),
    pr: {
      text: await prHeading.innerText(),
      href: await prHeading.getAttribute("href"),
      badges: await rail.locator("li.phase-pr .badge").allInnerTexts(),
    },
    delivery: await page.locator("#delivery-heading").innerText(),
  });

  // 7. repolish Task 15: the inbox lists the delivery under "Ready to review";
  //    its Review button opens the task page, which carries the PR link.
  await closeDetails(page); // P2e Task 4: the phone's Details sheet is modal
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click(); // repolish Task 5
  const delivered = page.getByRole("region", { name: "Ready" } /* P2e Task 5: Home's Ready */);
  // P2e Task 5: a watched PR is a ready row: its task, then the PR row
  const deliveryRow = delivered.locator("li.ready-row");
  await expect(deliveryRow).toHaveCount(1);
  await expect(page.getByRole("region", { name: "Needs you" }).locator("li.inbox-row")).toHaveCount(0); // P2e Task 5
  await checkPage(page, "inbox delivered", pages);
  await shot(page, "m4-pr");
  // fix round 1: the row's detail carries the PR's state again
  await expect(deliveryRow.getByTestId("pr-row").locator(".pr-state")).toHaveText("Open"); // P2e Task 5: the PR row says its state
  const deliveryHref = await deliveryRow.locator(".task-row-title") /* P2e Task 5 */.getAttribute("href");
  const deliveryTitles = await group(page, "Ready") /* P2e Task 5 */;
  const needsYouOnInbox = await group(page, "Needs you"); // fix round 1: read on the inbox
  const prLine = noAgo((await deliveryRow.getByTestId("pr-row").innerText()).replace(/\s+/g, " ").trim()) /* P2e Task 5 */;
  await deliveryRow.locator(".task-row-title") /* P2e Task 5 */.click();
  await page.waitForURL(/\/app\/tasks\/t_/); // P2e Task 5: Home's h1 must not stand in for the task page's
  await page.getByRole("button", { name: "Details", exact: true }).or(page.getByRole("region", { name: "Details" })).first().waitFor();
  await openSteps(page); // P2e Task 4
  const prLink = rail.getByRole("link", { name: "PR #1" });
  await expect(prLink).toBeVisible();
  steps.push({
    step: "7 the inbox lists the PR under Ready to review; Review opens it",
    needs_you: needsYouOnInbox,
    ready_to_review: deliveryTitles,
    delivery_href_is_task: (deliveryHref ?? "").startsWith("/app/tasks/"),
    pr_href: await prLink.getAttribute("href"),
    pr_line: prLine,
  });
  // end repolish Task 15

  steps.push({ step: "8 every page fits the phone and kept agent HTML as text", pages, dialogs });
  const result = await control(page.request, "/_test/finish", { steps });
  expect(
    result.match,
    `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`,
  ).toBe(true);
});

// M4 final product: the cap card's unresolved findings name files by path; a
// long path (no break opportunity) must wrap, not widen the phone. The flow
// above never reaches the cap, so this card is served from a stub of
// GET /api/questions/{id} (no server state, no artifact facts).
test("M4: a cap card with long paths fits the phone", async ({ page }) => {
  const longPath = `src/${"very_long_directory_name_".repeat(8)}module/handler.py`;
  const question = {
    id: "q_wide",
    run_id: null,
    workflow_id: "wf_wide",
    step_id: null,
    task_id: "t_wide",
    task_title: "Wide paths",
    kind: "failure",
    status: "pending",
    answer: null,
    answered_by: null,
    answered_via: null,
    answered_at: null,
    created_at: "2026-10-01T12:00:00+00:00",
    body: {
      error_kind: "cycle_cap",
      detail: "The reviewer still requires 1 correction after 5 correction cycles.",
      summary_plain: "One problem is left.",
      packets: [{ id: "P1", summary_plain: "Lock kept", file: longPath, line_start: 41 }],
      agent_config_paths: [`.claude/${"x".repeat(160)}.json`],
      actions: ["one_more_cycle", "publish_draft", "manual", "cancel"],
      plan: {},
    },
  };
  await page.route("**/api/questions/q_wide", (route) => route.fulfill({ json: question }));
  await page.goto("/app/questions/q_wide");
  const findings = page.getByRole("list", { name: "Unresolved findings" });
  await expect(findings.getByText(longPath, { exact: false })).toBeVisible();
  const px = await overflow(page);
  expect(px, "the cap card is wider than the phone").toBeLessThanOrEqual(0);
});

import { existsSync } from "node:fs";
import { type APIRequestContext, type Locator, type Page, chromium, expect, test } from "@playwright/test";
import { openSteps } from "./taskPage"; // P2e Task 4
import { card as boardCard, column, goTo, primary, titles } from "./board"; // gate: Home is a board

// M2b end to end against the real daemon (tests/e2e/m2b_server.py) serving the
// built dashboard: open the inbox, start a task from the form, watch the agent
// work live, answer its question from the keyboard, see the idle run under
// "Ready to review", chat with the orchestrator, reorder the queue on a phone.
// (repolish Task 15: the inbox is one list; it links and never answers.)
// No sign-in and no Web Push (user decisions): the Tailscale header is set in
// playwright.config.ts. Facts go to tests/e2e/artifacts/m2b_flow.e2e.json
// through the server (ids replaced by stable names); the flow waits on visible
// state only, never on sleeps.

type Step = { step: string } & Record<string, unknown>;

// Locally a missing Chromium skips with a message; on CI it fails, so the
// browser flow can never pass by not running.
const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

async function control(request: APIRequestContext, path: string, data?: unknown) {
  const response =
    data === undefined ? await request.get(path) : await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()}`).toBeTruthy();
  return response.json();
}

async function feedLines(page: Page): Promise<string[]> {
  // repolish Task 11: the run page's timeline: one line per step or group.
  return page.getByRole("list", { name: "Activity" }).locator(":scope > li").allInnerTexts();
}

// repolish Task 15: one Inbox list; an empty section is not drawn.
/** The row titles of one inbox section ([] when the section is not shown). */
async function group(page: Page, name: "Needs you" | "Working" | "Done"): Promise<string[]> {
  return titles(page, name); // gate: the board's card titles (Pair Task 17)
}
// end repolish Task 15

// gate: a task whose run finished its turn and waits for the operator
const IDLE_COLUMN = "Working" as const;

/** The card's task page, then its one run (the board links tasks, not runs). */
async function openRun(page: Page, c: Locator) {
  await c.locator(".card-title a").click();
  const runLink = page.getByRole("list", { name: "Runs" }).locator(`a[href*="/runs/"]`);
  await expect(runLink).toHaveCount(1);
  await runLink.click();
}

// repolish Task 22: the run's status badge and worker live inside the closed
// Details disclosure; a closed one reads as "" (innerText), so open it first.
async function runDetails(page: Page): Promise<{ status: string; worker: string }> {
  const details = page.locator("details.run-details");
  if (!(await details.evaluate((d) => (d as HTMLDetailsElement).open))) {
    await details.locator("> summary").click();
  }
  const status = await details.locator(".badge").innerText();
  const worker = await details.getByLabel("Worker").innerText();
  expect(status, "run status is empty").not.toBe("");
  expect(worker, "worker is empty").not.toBe("");
  return { status, worker };
}
// end repolish Task 22

test("M2b: inbox, start, watch, answer, inspect, chat, reorder", async ({ page, request }) => {
  const steps: Step[] = [];
  const answers: string[] = [];
  page.on("request", (r) => {
    if (r.method() === "POST" && /\/api\/questions\/[^/]+\/answer$/.test(r.url())) {
      answers.push(r.postData() ?? "");
    }
  });

  // 1. The dashboard opens on the inbox; the API needs the Tailscale header.
  await page.goto("/app/inbox"); // repolish Task 5
  await expect(page.getByRole("heading", { name: "Home", level: 1 }) /* P2e Task 5 */).toBeVisible();
  await expect(page.getByText("Nothing needs you.")).toBeVisible(); // repolish Task 15; P2e Task 5
  const me = await (await page.request.get("/api/me")).json();
  const outsider = await request.get("/api/overview", {
    headers: { "Tailscale-User-Login": "someone@example.com" },
  });
  steps.push({
    step: "1 the dashboard opens on the inbox",
    path: new URL(page.url()).pathname,
    nav: await page.getByRole("navigation", { name: "Main" }).getByRole("link").allInnerTexts(),
    // repolish Task 15: one list (Failures are "stuck" rows under Needs you)
    zero_state: await column(page, "Needs you").getByText("Nothing needs you.").innerText(), // gate: the board's empty column
    needs_you: await group(page, "Needs you"),
    done: await group(page, "Done"), // gate: the board's Done (was Ready)
    // end repolish Task 15
    me,
    api_as_someone_else: outsider.status(),
  });

  // 2. A task is created and started from the New task form.
  await page.goto("/app/tasks/new"); // repolish Task 4
  await page.getByRole("radio", { name: "Just make the change" }).check(); // P2e Task 5: Deliver is the default
  await page.getByLabel("Title").fill("Fix the README");
  await page.getByLabel("What should the agent do?").fill("Add a Usage section.");
  await page.getByRole("button", { name: "Start now" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Fix the README" })).toBeVisible(); // gate: the task card heads the page too
  const runLink = page.getByRole("list", { name: "Runs" }).locator(`a[href*="/runs/"]`); // repolish Task 7 (C29): the link reads as the role
  await expect(runLink).toHaveCount(1);
  await runLink.click();
  await expect(page.getByRole("list", { name: "Activity" })).toBeVisible();
  // Wait for the literal values before recording them (no point-in-time reads).
  // repolish Task 22: read both from the opened Details disclosure.
  await page.locator("details.run-details > summary").click();
  await expect(page.locator(".run-details .badge")).toHaveText("running");
  await expect(page.getByLabel("Worker")).toHaveText(/^claude · claude-a · build · branch sb\//);
  const started = await runDetails(page);
  steps.push({
    step: "2 a task is created and started from the form",
    run_status: started.status,
    worker: started.worker,
  });

  // 3. The agent works; the run page updates live (no reload), secrets redacted.
  await control(page.request, "/_test/agent/say", { text: "Reading README.md" });
  await control(page.request, "/_test/agent/tool", {
    tool: "Bash",
    input: { command: "GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123 uv run pytest -q" },
  });
  // repolish Task 11: the timeline says the step; the command is in the raw log.
  await expect(page.getByRole("list", { name: "Activity" }).getByText("Ran the tests")).toBeVisible();
  await expect(page.getByText("ghp_abcdefghijklmnopqrstuvwxyz0123")).toHaveCount(0);
  await page.screenshot({ path: "test-results/m2b-run.png", fullPage: true });
  steps.push({
    step: "3 agent text and tool calls appear live, secrets redacted",
    feed: await feedLines(page),
  });

  // 4. The agent asks permission; the question shows under "Needs you".
  const asked = await control(page.request, "/_test/agent/ask", {
    kind: "permission",
    body: { tool: "Bash", input: { command: "git push" }, title: "Claude wants to run git push" },
  });
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click(); // repolish Task 5
  const needsYou = page.getByRole("region", { name: "Needs you" });
  // gate: the task's card, with the server's plain line, never the command
  const askRow = boardCard(page, "Needs you", "Fix the README");
  await expect(askRow.getByText("Wants to use a tool")).toBeVisible();
  await expect(primary(askRow)).toHaveText("Answer");
  await expect(needsYou).not.toContainText("git push");
  // The nav count comes from the overview, the group from the inbox query.
  const questionsLink = page
    .getByRole("navigation", { name: "Main" })
    .getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */;
  await expect(questionsLink).toHaveText("Home1"); // P2e Task 5
  steps.push({
    step: "4 the agent's question waits under Needs you",
    question_id: asked.question_id,
    needs_you: await group(page, "Needs you"),
    pending_badge: await questionsLink.locator(".count").innerText(),
  });

  // 5. repolish Task 15: the inbox never answers: `a` sends nothing, with
  //    nothing selected or with the row selected by j; Enter opens the
  //    question, where `a` allows; the agent gets the answer.
  await page.keyboard.press("a"); // nothing selected: must send nothing
  await page.keyboard.press("j");
  await expect(askRow).toHaveAttribute("data-selected", "true"); // gate: the board's selection
  await page.keyboard.press("a"); // the list links, it never answers
  await page.keyboard.press("Enter");
  const card = page.getByRole("article", { name: "Permission question" });
  await expect(card.getByText("Claude wants to run git push")).toBeVisible();
  await expect(card).toHaveClass(/focused/);
  expect(answers, "the inbox sent an answer").toEqual([]);
  await page.keyboard.press("a");
  const received = await control(page.request, "/_test/agent/answer");
  await questionsLink.click();
  await expect(page.getByText("Nothing needs you.")).toBeVisible(); // P2e Task 5
  // end repolish Task 15
  const question = await (await page.request.get(`/api/questions/${asked.question_id}`)).json();
  steps.push({
    step: "5 a on the inbox sends nothing; Enter opens the question and a allows", // repolish Task 15
    answer_requests: answers.map((body) => JSON.parse(body)),
    agent_received: received,
    question: {
      id: question.id,
      status: question.status,
      answered_by: question.answered_by,
      answered_via: question.answered_via,
      answer: question.answer,
    },
  });

  // 6. The run continues, edits a file and goes idle: Ready to review.
  await control(page.request, "/_test/agent/write", {
    path: "USAGE.md",
    text: "# Usage\n\nRun it.\n",
  });
  await control(page.request, "/_test/agent/say", { text: "Pushed; added USAGE.md." });
  await control(page.request, "/_test/agent/idle", { summary: "Added a Usage section." });
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click();
  // gate: the idle run's task leaves Needs you; its card says the turn ended
  const finished = boardCard(page, IDLE_COLUMN, "Fix the README");
  await expect(finished).toBeVisible();
  await expect(column(page, "Needs you").locator("li[data-task]")).toHaveCount(0);
  const inboxGroups = {
    needs_you: await group(page, "Needs you"),
    working: await group(page, "Working"),
    done: await group(page, "Done"),
  };
  await openRun(page, finished);
  // end repolish Task 15
  await page.locator("details.run-details > summary").click(); // repolish Task 22
  await expect(page.locator(".run-details .badge") /* repolish Task 11 */).toHaveText("idle");
  // The badge (run query) and the feed (activity + stream) update separately.
  await expect(page.getByRole("list", { name: "Activity" }).getByText("Finished its turn")).toBeVisible(); // repolish Task 11
  const files = page.getByRole("list", { name: "Files changed" });
  await expect(files.getByText("USAGE.md")).toBeVisible();
  // Answering moves the run waiting -> running with its own run.status event
  // (Core.answer_question), so the feed shows "status → running" right after
  // "status → waiting".
  steps.push({
    step: "6 the run continues, goes idle and is ready to inspect",
    inbox: inboxGroups,
    run_status: (await runDetails(page)).status, // repolish Task 22
    feed: await feedLines(page),
    // repolish Task 22: the files, not their folder row.
    files_changed: await files.locator("details ul > li").allInnerTexts(),
  });

  // 7. Chat with the orchestrator; its reply streams in and "Working" clears.
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Chat" }).click();
  await page.getByLabel("Message to the orchestrator").fill("how are things?");
  await page.getByRole("button", { name: "Send" }).click();
  const conversation = page.getByRole("list", { name: "Conversation" });
  await expect(conversation.getByText("Fix the README is idle.", { exact: true })).toBeVisible();
  await expect(page.getByText(/^Working:/)).toHaveCount(0);
  steps.push({
    step: "7 the orchestrator's reply streams into the chat",
    conversation: await conversation.locator(".msg-text").allInnerTexts(), // chat UI: the message text
  });

  // 8. On a phone: three tasks queued, the first starts (one slot, the idle
  //    run holds none), the last waiting one is moved up with the buttons.
  await page.setViewportSize({ width: 390, height: 844 });
  for (const title of ["Write the changelog", "Bump the version", "Tag the release"]) {
    const created = await page.request.post("/api/tasks", {
      data: { title, repo: "app", queue: true },
    });
    expect(created.status()).toBe(201);
  }
  // P2e Task 5: the queue is "Up next" under Moving on Tasks (folded on a phone)
  await goTo(page, "Tasks"); // gate: behind More on a phone (Pair Task 25)
  await page.getByRole("button", { name: /^Moving/ }).click();
  const queue = page.getByRole("list", { name: "Queue" });
  await expect(queue.getByRole("link")).toHaveText(["Bump the version", "Tag the release"]);
  // The list moves at once (optimistic); the server's answer is awaited too.
  const reordered = page.waitForResponse(
    (r) => r.request().method() === "POST" && r.url().endsWith("/api/queue/reorder"),
  );
  // repolish Task 16: on a phone the ↑↓ buttons are gone; the ⋯ menu moves it.
  await page.getByLabel("Actions for Tag the release").click();
  await page.getByRole("button", { name: "Move to top" }).click();
  expect((await reordered).status()).toBe(200);
  await expect(queue.getByRole("link")).toHaveText(["Tag the release", "Bump the version"]);
  await page.getByLabel("Actions for Tag the release").click();
  await expect(page.getByRole("button", { name: "Move to top" })).toBeDisabled();
  await page.getByLabel("Actions for Tag the release").click();
  // end repolish Task 16
  const overview = await (await page.request.get("/api/overview")).json();
  await page.screenshot({ path: "test-results/m2b-phone-inbox.png", fullPage: true });
  steps.push({
    step: "8 on a phone the queue is reordered with the buttons",
    ui: await queue.getByRole("link").allInnerTexts(),
    api: overview.queue.map((t: { title: string }) => t.title),
    runs: overview.runs
      .map((r: { title: string; status: string }) => [r.title, r.status])
      .sort(),
  });

  // 9. Still on a phone: no page widens the viewport (a dropped `}` in
  //    styles.css once nested every Setup rule, so long hook commands and the
  //    instructions overflowed), and Inbox stays in reach after Personas.
  const nav = page.getByRole("navigation", { name: "Main" });
  const overflow = () =>
    page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
  /** Whether the link's whole box is on screen (not scrolled out of the nav). */
  const onScreen = async (name: string | RegExp) => {
    const box = await nav.getByRole("link", { name }).boundingBox();
    const width = page.viewportSize()?.width ?? 0;
    return box !== null && box.x >= 0 && box.x + box.width <= width;
  };
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click();
  // gate: by now another task runs and this one rests under Idle
  await page.getByRole("button", { name: "Show idle" }).click();
  await openRun(page, boardCard(page, "Idle", "Fix the README"));
  // repolish Task 11: the run's setup lives under its Details disclosure.
  await page.locator(".run-details > summary").click();
  const setup = page.getByRole("region", { name: "Setup" });
  await expect(setup).toBeVisible();
  for (const summary of ["What the repository ships", "Instructions sent"]) {
    await setup.getByText(summary).click();
  }
  const hook = setup.getByText(/^Hook Stop: /);
  await expect(hook).toBeVisible();
  await expect(setup.locator("pre")).toBeVisible();
  const hookText = await hook.innerText();
  const runOverflow = await overflow();
  expect(runOverflow, "the run page is wider than the phone").toBeLessThanOrEqual(0);
  await page.screenshot({ path: "test-results/m2b-phone-run.png", fullPage: true });
  await page.goto("/app/settings/agents"); // repolish Task 4
  await expect(page.getByRole("list", { name: "Personas" }).getByRole("listitem").first()).toBeVisible();
  const personasOverflow = await overflow();
  expect(personasOverflow, "the Personas page is wider than the phone").toBeLessThanOrEqual(0);
  const inboxOnScreen = await onScreen(/^Home/); // P2e Task 5: the Inbox is Home
  expect(inboxOnScreen, "Home scrolled out of the nav").toBe(true);
  await page.screenshot({ path: "test-results/m2b-phone-personas.png", fullPage: true });
  await page.goto("/app/tasks/new"); // repolish Task 4
  await expect(page.getByRole("heading", { name: "New task", level: 2 })).toBeVisible();
  // One control per label: a select wrapped in its label once matched
  // getByLabel("Mode") twice ("Default for this mode" is a Persona option).
  await expect(page.getByRole("group", { name: "Mode" })).toHaveCount(1); // P2e Task 5: a segmented choice
  await page.getByRole("radio", { name: "Just make the change" }).check(); // P2e Task 5: one Persona select
  await expect(page.getByLabel("Persona")).toHaveCount(1);
  const newTaskOverflow = await overflow();
  expect(newTaskOverflow, "New task is wider than the phone").toBeLessThanOrEqual(0);
  // M4b Task 16: Review stack swaps in the PR-link request; long links and
  // the order preview wrap instead of widening the phone.
  await page.getByRole("radio", { name: "Review a stack" }).check(); // P2e Task 5: a segmented choice
  const links = page.getByLabel("Pull request links, bottom of the stack first");
  await links.fill(
    [11, 12, 13]
      .map((n) => `https://github.com/an-owner-with-a-long-name/a-repository-with-a-long-name/pull/${n}/files?diff=split`)
      .join(" "),
  );
  await expect(page.getByLabel("Order")).toHaveText("#11 → #12 → #13");
  await expect(page.getByLabel("Title")).toHaveCount(0);
  const stackRequestOverflow = await overflow();
  expect(stackRequestOverflow, "the stack request is wider than the phone").toBeLessThanOrEqual(0);
  await page.screenshot({ path: "test-results/m4b-phone-stack-request.png", fullPage: true });
  // end M4b Task 16
  await page.keyboard.press("Escape"); // repolish Task 16: /tasks/new is a modal sheet; close it to reach the tabs
  // M3c: Settings with the account list (Check now answers 409 here: this
  // build has no health checks) and the Add repo form (GitHub is not set up:
  // the picker's 409 message, with its fix, must wrap; so must a long slug).
  // repolish Task 21: Settings is six pages; each card is checked on its own.
  await page.goto("/app/settings/accounts"); // P2e Task 9: Accounts has its own group
  // repolish Task 22: accounts are cards (health, running count, meters, Check now).
  const accountCards = page.getByRole("region", { name: "claude-a", exact: true });
  await expect(accountCards).toBeVisible();
  const accountRoles = {
    cards: await page.locator("section.account-card").count(),
    heading: await accountCards.getByRole("heading", { level: 3 }).innerText(),
    has_check_now: await accountCards.getByRole("button", { name: "Check claude-a now" }).count(),
  };
  await accountCards.getByRole("button", { name: "Check claude-a now" }).click();
  const checkAlert = page.getByRole("alert").filter({ hasText: "claude-a:" });
  await expect(checkAlert).toBeVisible();
  expect(await overflow(), "Agents & accounts is wider than the phone").toBeLessThanOrEqual(0); // repolish Task 21
  const firstCard = page.locator("section.account-card").first();
  const accountRow = {
    name: await firstCard.getByRole("heading", { level: 3 }).innerText(),
    health: await firstCard.locator(".health-dot").innerText(),
    state: await firstCard.locator("p.muted").first().innerText(),
    running: await firstCard.locator("p:not(.muted)").first().innerText(),
  };
  const checkNowText = await checkAlert.innerText();
  await page.goto("/app/settings/repositories"); // repolish Task 21
  await page.getByRole("button", { name: "Add repo" }).click();
  const pickerAlert = page.getByRole("alert").filter({ hasText: "GitHub is not set up" });
  await expect(pickerAlert).toBeVisible();
  const longSlug = `octo/${"a-very-long-repository-name-without-breaks".repeat(3)}`;
  await page.getByLabel("Repository (owner/name)").fill(longSlug);
  await expect(page.getByRole("button", { name: `Add ${longSlug}` })).toBeEnabled();
  const pickerText = await pickerAlert.locator(".sb-notice-body").innerText(); // repolish Task 21; P2e Task 2: the text, not the "more" or Retry buttons
  expect(await overflow(), "Repositories is wider than the phone").toBeLessThanOrEqual(0); // repolish Task 21
  await page.goto("/app/settings/integrations"); // repolish Task 21; Pair Task 24: Integrations
  // M3c github login: GitHub is not set up here, so the section shows the
  // CLI command (with --config <dir>), which must wrap at phone width too.
  const githubSection = page.getByRole("region", { name: "GitHub", exact: true }); // P2b gate: "GitHub issues" also matches
  await expect(githubSection.getByText(/^GitHub isn't set up yet\./)).toBeVisible(); // repolish Task 22
  await githubSection.getByText("Set up manually").click(); // repolish Task 22
  const githubCommand = await githubSection.locator("pre.command").innerText();
  // end M3c github login
  // M4L Task 12: this daemon has no Linear intake, so Settings shows the
  // off card with its login command, which must wrap at phone width too.
  const linearCard = page.getByRole("region", { name: "Linear", exact: true });
  await expect(linearCard.getByText("Linear isn't connected. Connect it to start tasks from issues.")).toBeVisible(); // repolish Task 22
  await linearCard.getByText("Set up manually").click(); // repolish Task 22
  await expect(linearCard.locator("pre.command")).toBeVisible();
  // end M4L Task 12
  const settingsOverflow = await overflow();
  expect(settingsOverflow, "Settings is wider than the phone").toBeLessThanOrEqual(0);
  await page.screenshot({ path: "test-results/m3c-phone-settings.png", fullPage: true });
  // Read before leaving Settings (M4 Task 19 visits the delivery pages next).
  const settingsFacts = {
    // By DOM: at phone width the rows are cards (display: block).
    account_row: accountRow,
    account_roles: accountRoles,
    check_now: checkNowText,
    picker: pickerText,
    github_command: githubCommand, // M3c github login
  };
  // M4 Task 19: a delivered workflow's timeline (long SHAs, paths, slug,
  // argv and an output tail with no break opportunity) and a plan waiting
  // at its gate (raw HTML, a javascript: link, long unbroken lines) fit the
  // phone; the plan's bottom bar is on screen. Nothing is answered.
  const seeded = await control(page.request, "/_test/deliveries", {});
  await page.goto(`/app/tasks/${seeded.delivered}`);
  const rail = await openSteps(page); // P2e Task 4: every step is in Details
  await expect(rail.getByRole("link", { name: "PR #1" })).toBeVisible();
  await expect(rail.getByRole("heading", { name: "Review r2" })).toBeVisible();
  await expect(rail.getByText(/^AssertionError:/)).toBeVisible();
  for (const summary of await rail.locator("details > summary").all()) await summary.click();
  const timelineHeadings = await rail.getByRole("heading").allInnerTexts();
  const timelineOverflow = await overflow();
  expect(timelineOverflow, "the delivery timeline is wider than the phone").toBeLessThanOrEqual(0);
  await page.screenshot({ path: "test-results/m4-phone-timeline.png", fullPage: true });
  await page.goto(`/app/tasks/${seeded.gate}/plan`);
  await expect(page.getByRole("heading", { name: "Plan v1" })).toBeVisible();
  const bar = page.getByRole("group", { name: "Plan decision" });
  await expect(bar.getByRole("button", { name: "Approve" })).toBeEnabled();
  const barBox = await bar.boundingBox();
  const viewport = page.viewportSize() ?? { width: 0, height: 0 };
  const barOnScreen =
    barBox !== null && barBox.y >= 0 && barBox.y + barBox.height <= viewport.height;
  expect(barOnScreen, "the plan's bottom bar is off screen").toBe(true);
  const planHtml = {
    img: await page.locator(".markdown img").count(),
    script: await page.locator(".markdown script").count(),
    links: await page.locator(".markdown a").evaluateAll((as) => as.map((a) => a.getAttribute("href"))),
  };
  expect(planHtml).toEqual({ img: 0, script: 0, links: ["https://example.com/docs"] });
  const planOverflow = await overflow();
  expect(planOverflow, "the plan page is wider than the phone").toBeLessThanOrEqual(0);
  await page.screenshot({ path: "test-results/m4-phone-plan.png", fullPage: true });
  await bar.getByRole("button", { name: "Edit" }).click();
  await expect(page.getByRole("textbox", { name: "Plan Markdown" })).toBeVisible();
  const editorOverflow = await overflow();
  expect(editorOverflow, "the plan editor is wider than the phone").toBeLessThanOrEqual(0);
  await page.getByRole("region", { name: "Edit the plan" }).getByRole("button", { name: "Close" }).click();
  await bar.getByRole("button", { name: "Request changes" }).click();
  await expect(page.getByRole("textbox", { name: "What should change?" })).toBeVisible();
  const changesOverflow = await overflow();
  expect(changesOverflow, "the change request sheet is wider than the phone").toBeLessThanOrEqual(0);
  // end M4 Task 19
  steps.push({
    step: "9 on a phone no page is wider than the screen and Inbox stays in reach",
    hook: hookText,
    settings: settingsFacts,
    overflow_px: {
      run: runOverflow,
      personas: personasOverflow,
      new_task: newTaskOverflow,
      settings: settingsOverflow,
      // M4 Task 19
      delivery_timeline: timelineOverflow,
      plan_page: planOverflow,
      plan_editor: editorOverflow,
      plan_request_changes: changesOverflow,
    },
    // M4 Task 19
    delivery: {
      timeline_headings: timelineHeadings,
      plan_bar_on_screen: barOnScreen,
      plan_html: planHtml,
    },
    inbox_on_screen_after_personas: inboxOnScreen,
    nav_on_screen: Object.fromEntries(
      await Promise.all(
        ["Home", "Agents", "Chat"].map( // gate: the phone's bottom bar (Pair Task 25); the rest is behind More
          async (name) => [name, await onScreen(new RegExp(`^${name}`))],
        ),
      ),
    ),
    more_on_screen: await (async () => {
      const box = await nav.getByRole("button", { name: /^More/ }).boundingBox();
      return box !== null && box.x >= 0 && box.x + box.width <= (page.viewportSize()?.width ?? 0);
    })(),
  });

  const result = await control(page.request, "/_test/finish", { steps });
  expect(
    result.match,
    `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`,
  ).toBe(true);
});

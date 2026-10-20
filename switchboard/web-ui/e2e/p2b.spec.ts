import { existsSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, type Page, test } from "@playwright/test";
import { closeDetails, details, openSteps } from "./taskPage";
import { openGateQuestion, primary } from "./board"; // gate: Home is a board

// P2b Task 10: an issue a teammate (alice) labelled `switchboard` on GitHub ->
// Home's "From GitHub" item -> Start -> plan gate -> approve -> build,
// validation, review -> PR, with the comment rows on the task page. At phone
// (390 px) and desktop (1280 px) width, against the real daemon, delivery
// engine, issues intake and outbox (tests/e2e/p2b_server.py on the P2b E2E
// harness). Fakes only at the edges: the fake gh (driven through
// /_test/github/*), the agents (/_test/agent/*), the orchestrator's model, the
// GitHub remote, the validation sandbox. The issue's title and body carry HTML
// on purpose: it must stay text everywhere (R18). Every page is checked for
// sideways scroll, injected elements and axe (serious or critical), in both
// themes. Facts go to tests/e2e/artifacts/p2b_browser.e2e.json through the
// server; screenshots go to e2e/screens/p2b-*.png (committed, never compared).
// The flow waits on visible state only, never on sleeps.
//
// Ways this flow can fail, written first:
// 1. Settings does not name the operator after Poll now;
// 2. the teammate's issue does not show live under Needs you, or not as
//    "octo/app#N labelled by alice", or its title renders as markup;
// 3. Start does not admit it, or the plan gate does not appear;
// 4. approving does not produce "plan approved · succeeded" after a pump;
// 5. the PR does not appear for the issue's task, or "pr opened" is not sent;
// 6. a page scrolls sideways or fails axe in light or dark.

type Step = { step: string } & Record<string, unknown>;

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

const IMG = (who: string) => `<img src=x onerror="window.sbPwned='${who}'">`;
const SCRIPT = (who: string) => `<script>window.sbPwned='${who}'</script>`;
const TITLE = `Queueing a locked task ${IMG("title")} answers 202 ${SCRIPT("title")}`;
const BODY = `POST /queue on a locked task should be a 409. ${IMG("body")}`;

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

const injected = (page: Page) =>
  page.evaluate(() => ({
    img: document.querySelectorAll("#root img").length,
    script: document.querySelectorAll("#root script").length,
    iframe: document.querySelectorAll("#root iframe").length,
    ran: (window as unknown as { sbPwned?: string }).sbPwned ?? null,
  }));
const CLEAN = { img: 0, script: 0, iframe: 0, ran: null };

/** No sideways scroll, no injected element, no serious or critical axe
 * violation, in light and dark; the page is left in light. */
async function checkPage(page: Page, name: string, checks: Record<string, unknown>) {
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  expect(sideways, `${name} is wider than the screen`).toBeLessThanOrEqual(0);
  expect(await injected(page), `${name} rendered issue or agent HTML`).toEqual(CLEAN);
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    const { violations } = await new AxeBuilder({ page }).analyze();
    const bad = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
    expect(
      bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`),
      `${name}: axe in ${scheme}`,
    ).toEqual([]);
  }
  checks[name] = { overflow_px: sideways, injected: CLEAN, axe: "clean in light and dark" };
}

async function shot(page: Page, name: string, project: string) {
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `e2e/screens/p2b-${name}-${project}.png`, fullPage: true });
}

/** The comment rows on the task page ("comment: plan approved · succeeded"). */
const opRows = (page: Page) =>
  page.getByRole("list", { name: "GitHub write-back" }).getByRole("listitem").locator("> span").allInnerTexts();

test("P2b: a teammate's GitHub issue -> Start -> plan gate -> PR with comment rows", async ({ page, request }, info) => {
  const project = info.project.name;
  const number = project === "phone" ? 12 : 13;
  const ref = `octo/app#${number}`;
  const steps: Step[] = [];
  const pages: Record<string, unknown> = {};
  const dialogs: string[] = [];
  page.on("dialog", (d) => {
    dialogs.push(d.message());
    void d.dismiss();
  });
  const nav = page.getByRole("navigation", { name: "Main" });
  const desktop = project === "desktop";

  // 1. Settings -> Integrations -> GitHub issues: Poll now, the operator is named.
  await page.goto("/app/settings/integrations");
  const card = page.getByRole("region", { name: "GitHub issues", exact: true });
  await card.getByRole("button", { name: "Poll now" }).click();
  await expect(card.getByText(/^Operator octo-op/)).toBeVisible();
  await expect(card.getByText(/^\d+ of \d+ GitHub deliveries open/)).toBeVisible();
  await checkPage(page, "settings", pages);
  steps.push({
    step: "1 Settings: the card names the operator and the repos",
    operator: await card.locator("> p").first().innerText(),
  });

  // 2. Alice labels an issue; a poll puts it under Needs you, live.
  await nav.getByRole("link", { name: /^Home/ }).click();
  await expect(page.getByRole("heading", { name: "Home", level: 1 })).toBeVisible();
  await control(request, "/_test/github/issue", {
    number,
    title: TITLE,
    body: BODY,
    labelled_by: "alice",
  });
  const polled = await control(request, "/_test/github/poll", {});
  const needsYou = page.getByRole("region", { name: "Needs you" });
  const fromGitHub = needsYou.getByRole("region", { name: "From GitHub" });
  const item = fromGitHub.getByRole("listitem").first();
  await expect(item.getByText(`${ref} labelled by alice`)).toBeVisible();
  const start = item.getByRole("button", { name: `Start ${ref}` });
  await expect(start).toBeVisible();
  await expect(item.locator(".github-title")).toHaveText(TITLE);
  await checkPage(page, "home with the GitHub item", pages);
  await shot(page, "inbox", project);
  steps.push({
    step: "2 a poll puts alice's issue under Needs you, waiting for Start",
    poll: polled,
    item: (await item.innerText()).split("\n").filter(Boolean),
    title_is_text: (await item.locator(".github-title").innerText()) === TITLE,
  });

  // 3. Start admits it and opens the task; the planner hands in plan v1.
  await start.click();
  await expect(page).toHaveURL(/\/app\/tasks\/[^/]+$/);
  const taskUrl = new URL(page.url()).pathname;
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(TITLE);
  await details(page);
  const badge = page.getByRole("region", { name: "GitHub issue", exact: true });
  await expect(badge.getByText(`From GitHub ${ref}`)).toBeVisible();
  await checkPage(page, "task page after Start", pages);
  const badgeText = await badge.locator("> p").first().innerText();
  await control(request, "/_test/agent/plan", {
    md: PLAN_MD,
    summary: "Answer 409 when a locked task is queued.",
    criteria: ["POST /queue answers 409 for a locked task"],
  });
  const gateState = await control(request, "/_test/agent/finish", {});
  await closeDetails(page);
  await nav.getByRole("link", { name: /^Home/ }).click();
  const gateLink = primary(needsYou.locator(`li[data-task] > article.task-card:has(.card-title a[href="${taskUrl}"])`)); // gate: this task's card
  await expect(gateLink).toBeVisible();
  await expect(gateLink).toHaveText("Approve");
  await expect(gateLink).toHaveAttribute("href", /^\/app\/tasks\/t_[^/]+\/plan$/);
  await expect(fromGitHub).toHaveCount(0); // started: the issue left the list
  await checkPage(page, "home with the gate", pages);
  steps.push({
    step: "3 Start admits the issue; plan v1 waits at the gate under Needs you",
    badge: badgeText,
    after_finish: gateState,
  });

  // 4. Plan gate -> approve (the plan page names the issue); a pump sends the comment.
  await openGateQuestion(page); // gate: the board's Approve skips this page
  const gateCard = page.getByRole("article", { name: "Plan approval question" });
  const openPlan = gateCard.getByRole("link", { name: "Open the plan (v1)" });
  await expect(openPlan).toBeVisible();
  await openPlan.click();
  await expect(page.getByRole("heading", { name: "Plan v1" })).toBeVisible();
  const planBadge = page.getByRole("region", { name: "GitHub issue", exact: true });
  await expect(planBadge.getByText(`From GitHub ${ref}`)).toBeVisible();
  const bar = page.getByRole("group", { name: "Plan decision" });
  await expect(bar.getByRole("button", { name: "Approve" })).toBeEnabled();
  await checkPage(page, "plan v1", pages);
  await bar.getByRole("button", { name: "Approve" }).click();
  await expect(page.getByRole("group", { name: "Plan decision" })).toHaveCount(0);
  await page.goto(taskUrl);
  await details(page);
  const ops = page.getByRole("list", { name: "GitHub write-back" });
  await expect(ops).toHaveCount(0); // nothing is sent before the pump
  const pumped1 = await control(request, "/_test/github/pump", {});
  await expect(ops.getByText("comment: plan approved · succeeded")).toBeVisible();
  await checkPage(page, "task page after the plan comment", pages);
  steps.push({
    step: "4 approved; the plan comment succeeds",
    pump: pumped1,
    rows: await opRows(page),
  });

  // 5. Build -> validation -> review approved -> PR; a pump sends the PR comment.
  const rail = await openSteps(page);
  await expect(rail).toBeVisible();
  await control(request, "/_test/agent/build", {
    files: { "core/queue.py": QUEUE_PY, "tests/test_queue.py": QUEUE_TEST },
    message: "queue: 409 for a runtime-locked task",
    summary: "Queueing a locked task answers 409; a test covers both cases.",
  });
  const afterBuild = await control(request, "/_test/agent/finish", {});
  await expect(rail.getByRole("heading", { name: "Review r1" })).toBeVisible();
  await control(request, "/_test/agent/review", {
    verdict: "approved",
    summary: "The change matches the plan.",
  });
  const afterReview = await control(request, "/_test/agent/finish", {});
  const pr = rail.getByRole("link", { name: /^PR #\d+/ });
  await expect(pr).toBeVisible();
  // The daemon's job pumps again until the PR comment is out; so does the flow.
  let pumped2: unknown;
  await expect
    .poll(
      async () => {
        pumped2 = await control(request, "/_test/github/pump", {});
        return (await opRows(page)).join(" | ");
      },
      { timeout: 30_000 },
    )
    .toContain("comment: pr opened · succeeded")
    .catch((error: Error) => {
      throw new Error(`${error.message}\nlast pump: ${JSON.stringify(pumped2)}`);
    });
  await checkPage(page, "task page delivered", pages);
  await shot(page, "task", project);
  steps.push({
    step: "5 build, validation, review approved -> a PR; the PR comment succeeds",
    after_build: afterBuild,
    after_review: afterReview,
    pr_href_is_github: ((await pr.getAttribute("href")) ?? "").startsWith("https://github.com/"),
    pump: pumped2,
    rows: await opRows(page),
  });

  // 6. Home lists the open PR under Needs you (pr.ready); nothing from GitHub waits.
  await closeDetails(page);
  await nav.getByRole("link", { name: /^Home/ }).click();
  await expect(page.getByRole("heading", { name: "Home", level: 1 })).toBeVisible();
  await expect(needsYou.getByRole("region", { name: "From GitHub" })).toHaveCount(0);
  // gate: this project's task (the phone and the desktop share the server)
  await expect(primary(needsYou.locator(`li[data-task] > article.task-card:has(.card-title a[href="${taskUrl}"])`))).toHaveText("Open PR");
  await checkPage(page, "home delivered", pages);
  steps.push({ step: "6 every page fits the screen and kept issue HTML as text", pages, dialogs, desktop });

  const result = await control(request, "/_test/finish", { project, steps });
  expect(
    result.match,
    `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`,
  ).toBe(true);
});

import { existsSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, type Page, test } from "@playwright/test";
import { closeDetails, details } from "./taskPage";

// P2b Task 10: an issue a teammate (alice) labelled `switchboard` on GitHub ->
// Home's "From GitHub" item -> Start -> the task page naming the issue.
// 031 Task 14: Start admits a composed task; the plan gate, build and PR of a
// Deliver task (and their comments) went with Deliver. At phone (390 px) and
// desktop (1280 px) width, against the real daemon, issues intake and outbox
// (tests/e2e/p2b_server.py on the P2b E2E harness). Fakes only at the edges:
// the fake gh (driven through /_test/github/*), the agents, the orchestrator's
// model, the GitHub remote. The issue's title and body carry HTML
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
// 3. Start does not admit it, or the task page does not name the issue;
// 4. a page scrolls sideways or fails axe in light or dark.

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
    // 083 T8: tiles fade between themes (background-color transition); axe reads the colour
    // mid-fade (#797a79) unless the page has settled first.
    await page.evaluate(() => Promise.all(document.getAnimations().map((a) => a.finished.catch(() => undefined))));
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

test("P2b: a teammate's GitHub issue -> Start -> the task names the issue", async ({ page, request }, info) => {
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
  await nav.getByRole("link", { name: /^Inbox/ }).click(); // 086 T4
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

  // 3. Start admits it and opens the task, which names the issue.
  await start.click();
  await expect(page).toHaveURL(/\/app\/tasks\/[^/]+$/);
  const taskUrl = new URL(page.url()).pathname;
  await expect(page.getByRole("heading", { level: 1 })).toHaveText(TITLE);
  await details(page);
  const badge = page.getByRole("region", { name: "GitHub issue", exact: true });
  await expect(badge.getByText(`From GitHub ${ref}`)).toBeVisible();
  await checkPage(page, "task page after Start", pages);
  const badgeText = await badge.locator("> p").first().innerText();
  await shot(page, "task", project);
  await closeDetails(page);
  await nav.getByRole("link", { name: /^Inbox/ }).click(); // 086 T4
  await expect(page.getByRole("heading", { name: "Home", level: 1 })).toBeVisible();
  await expect(fromGitHub).toHaveCount(0); // started: the issue left the list
  await checkPage(page, "home after Start", pages);
  steps.push({
    step: "3 Start admits the issue; the task page names it",
    badge: badgeText,
    url_is_task: taskUrl.startsWith("/app/tasks/"),
  });

  steps.push({ step: "4 every page fits the screen and kept issue HTML as text", pages, dialogs, desktop });

  const result = await control(request, "/_test/finish", { project, steps });
  expect(
    result.match,
    `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`,
  ).toBe(true);
});

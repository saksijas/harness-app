import { existsSync } from "node:fs";
import { type APIRequestContext, type Page, chromium, expect, test } from "@playwright/test";
import { closeDetails, details } from "./taskPage"; // P2e Task 4

// M4L Task 15: an issue a teammate (Ana) labelled `switchboard` in Linear ->
// the inbox's "From Linear" item -> Start -> the task page naming the issue.
// 031 Task 14: Start admits a composed task; the plan gate, build and PR of a
// Deliver task (and their write-backs) went with Deliver.
// Phone width (390 px) throughout, against the real daemon, Linear intake and
// outbox (tests/e2e/m4l_server.py on the M4L E2E harness).
// Fakes only at the edges: Linear (FakeLinear, driven through
// /_test/linear/*), the agents, the orchestrator's model, gh, the GitHub
// remote. The issue's title carries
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

test("M4L: a teammate's Linear issue -> Start -> the task names the issue", async ({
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
  await page.goto("/app/settings/integrations");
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

  // 3. Start admits it and opens the task, which names the issue.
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
  await closeDetails(page); // P2e Task 4
  await nav.getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click(); // repolish Task 5
  // Started: the issue left the Linear list.
  await expect(fromLinear).toHaveCount(0);
  await checkPage(page, "inbox after Start", pages);
  steps.push({
    step: "3 Start admits the issue; the task page names it",
    task_page: { ...started, url_is_task: taskUrl.startsWith("/app/tasks/") },
  });

  steps.push({ step: "4 every page fits the phone and kept Linear HTML as text", pages, dialogs });
  const result = await control(page.request, "/_test/finish", { steps });
  expect(
    result.match,
    `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`,
  ).toBe(true);
});

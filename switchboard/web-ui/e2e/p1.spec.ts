import { existsSync } from "node:fs";
import { type APIRequestContext, chromium, expect, test } from "@playwright/test";

// Phase 1 browser flow against the real daemon (tests/e2e/p1_server.py).
// Each Phase 1 task adds its test here, fenced `// P1 Task <n>`.

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

type Steps = Record<string, unknown>[];

async function control(request: APIRequestContext, path: string, data?: unknown) {
  const response = data === undefined ? await request.post(path) : await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()} ${await response.text()}`).toBeTruthy();
  return response.json();
}

async function finish(request: APIRequestContext, project: string, suite: string, steps: Steps) {
  const { match, rendered } = await control(request, "/_test/finish", { project, suite, steps });
  expect(match, rendered).toBe(true);
}

// P1 Task 5: the capacity rows.
// Ways it can fail, written first:
// 1. the Accounts card has no capacity rows, or fewer than the accounts;
// 2. a 7 h old reading shows percents instead of "stale";
// 3. a fresh reading shows "stale";
// 4. the rows scroll the page sideways at 390px.
test("capacity rows: three accounts, one stale", async ({ page, request }, info) => {
  const { now } = await control(request, "/_test/capacity_world");
  await page.clock.setFixedTime(new Date(now));
  await page.goto("/app/settings/agents");
  const rows = page.getByRole("list", { name: "Account capacity" }).getByRole("listitem");
  await expect(rows).toHaveCount(3);
  const text = await rows.allTextContents();
  const stale = rows.filter({ hasText: "stale" });
  await expect(stale).toHaveCount(1);
  await expect(stale).toContainText("claude-b");
  await expect(stale).not.toContainText("%");
  await expect(rows.filter({ hasText: "claude-a" })).toContainText("session 42% (resets 14:00)");
  await expect(rows.filter({ hasText: "codex-a" })).toContainText("weekly 61%");
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(sideways).toBe(false);
  await finish(request, info.project.name, "capacity", [
    { step: "capacity rows", rows: text.map((t) => t.replace(/\s+/g, " ").trim()), sideways },
  ]);
});
// end P1 Task 5

// P1 Task 10: the work report page.
// Ways it can fail, written first:
// 1. the page does not show the task's PR link;
// 2. the slow build is not listed as slow (with its time);
// 3. the sections are not all there, or Blocked is not first;
// 4. the page scrolls sideways at 390px.
test("report page: PR link and the slow step", async ({ page, request }, info) => {
  const { task_id: taskId, pr_url: prUrl } = await control(request, "/_test/report_world");
  await page.goto(`/app/tasks/${taskId}/report`);
  await expect(page.getByRole("heading", { name: "Queue answers 409", level: 2 })).toBeVisible();
  const headings = await page.getByRole("heading", { level: 3 }).allTextContents();
  expect(headings).toEqual(["Blocked", "Shipped", "Time", "Issues"]);
  await expect(page.getByRole("link", { name: prUrl })).toHaveAttribute("href", prUrl);
  const slow = page.getByRole("list", { name: "Slow steps" }).getByRole("listitem");
  await expect(slow).toHaveCount(1);
  await expect(slow).toContainText("Slow: build 2h00m");
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(sideways).toBe(false);
  await finish(request, info.project.name, "report", [
    { step: "report page", headings, slow: await slow.allTextContents(), prUrl, sideways },
  ]);
});
// end P1 Task 10

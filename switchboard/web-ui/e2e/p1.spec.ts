import { existsSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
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
  const steps: Steps = [];
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/settings/accounts");
    const bars = page.getByTestId("capacity-bar");
    await expect(bars).toHaveCount(3);
    const stale = bars.filter({ hasText: "updated" });
    await expect(stale).toHaveCount(1);
    await expect(stale).toHaveAttribute("data-stale", "true");
    await expect(stale).toContainText("updated 7 h ago");
    await expect(bars.and(page.locator('[data-stale="false"]'))).toHaveCount(2);
    // P2e Task 7: the fill is the share left; no used-percent wording, no prices
    const claudeA = page.getByRole("region", { name: "claude-a" });
    await expect(claudeA.getByText("58% left")).toBeVisible();
    await expect(claudeA.getByText("39% left")).toBeVisible();
    await expect(claudeA.getByText(/resets .*(AM|PM)/).first()).toBeVisible();
    await expect(page.getByRole("region", { name: "codex-a" }).getByText("39% left")).toBeVisible();
    await expect(page.locator("main")).not.toContainText(/% of .* used|\$/);
    const sideways = await page.evaluate(
      () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
    );
    expect(sideways).toBe(false);
    const { violations } = await new AxeBuilder({ page }).analyze();
    expect(
      violations.filter((v) => v.impact === "serious" || v.impact === "critical").map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`),
      `axe ${scheme}`,
    ).toEqual([]);
    await page.screenshot({
      path: `e2e/screens/p2e-t7-capacity-${scheme}-${info.project.name}.png`,
      fullPage: true,
    });
    steps.push({
      step: `capacity ${scheme}`,
      rows: (await bars.evaluateAll((els) => els.map((e) => (e as HTMLElement).innerText))).map((t) =>
        t.replace(/\s+/g, " ").trim(),
      ),
      sideways,
    });
  }
  await finish(request, info.project.name, "capacity", steps);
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
  await expect(page.getByRole("heading", { name: "Queue answers 409", level: 1 })).toBeVisible();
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

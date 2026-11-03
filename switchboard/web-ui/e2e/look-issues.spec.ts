import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// Pair Task 22: the Issues page, against tests/e2e/look_server.py's
// /_test/issues_world: GitHub octo/app#12 (mine), #13 (a PR), #14 (a hostile
// title, assigned to ana), #15 (already has a task) and Linear ENG-1 (mine).
//
// Ways it can fail, written first:
// 1. a tab showing the wrong rows (Me must be #12 and ENG-1 only);
// 2. a title as HTML or Markdown (an image, bold, code) instead of plain text;
// 3. Start work enabled on a row that has a task, or offered on a PR;
// 4. sideways scroll on a phone (a wide table) or an axe failure, either theme;
// 5. Start work not saying it asked the orchestrator.

needChromium();

test("issues: tabs, pills, Start work", async ({ page, request }, info) => {
  const who = info.project.name;
  const { linked } = await seed<{ linked: string }>(request, "/_test/issues_world");
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/issues");
    await expect(page.getByRole("heading", { level: 1, name: "Issues" })).toBeVisible();
    const rows = who === "desktop" ? page.locator("tbody tr") : page.locator("li.issue-row");
    await expect(rows).toHaveCount(5);
    if (who === "desktop") await expect(page.getByRole("table")).toBeVisible();
    else await expect(page.getByRole("table")).toHaveCount(0);

    // 2. untrusted text is text
    await expect(page.getByText("Use **bold** and `code`")).toBeVisible();
    await expect(page.locator("main img, main script, main strong")).toHaveCount(0);
    await expect(page.locator(".issue-title", { hasText: "Use **bold**" }).locator("*")).toHaveCount(0);
    await checkPage(page, `issues-${scheme}`);
    await shoot(page, "t22-issues", scheme, who);

    // 1. Me: the gh viewer's issue and the Linear viewer's, nothing else
    await page.getByRole("tab", { name: "Me" }).click();
    await expect(page).toHaveURL(/tab=me/);
    await expect(rows).toHaveCount(2);
    await expect(page.getByText("Fix the login")).toBeVisible();
    await expect(page.getByText("Plan the migration")).toBeVisible();
    await shoot(page, "t22-issues-me", scheme, who);

    // 3. a PR has no Start work
    await page.getByRole("tab", { name: "PRs" }).click();
    await expect(rows).toHaveCount(1);
    await expect(page.getByText("Add the export")).toBeVisible();
    await expect(page.getByRole("button", { name: /Start work/ })).toHaveCount(0);

    // 3. the row with a task: Start work is off and the task opens
    await page.getByRole("tab", { name: "Issues" }).click();
    await expect(rows).toHaveCount(4);
    const done = rows.filter({ hasText: "Tidy the README" });
    await expect(done.getByRole("button", { name: /Start work/ })).toBeDisabled();
    await expect(done.getByRole("link", { name: "Open task" })).toHaveAttribute("href", `/app/tasks/${linked}`);
    await checkPage(page, `issues-tab-${scheme}`);

    // 5. Start work asks the orchestrator
    await page.getByRole("tab", { name: "All" }).click();
    const free = rows.filter({ hasText: "Fix the login" });
    await expect(free.getByRole("button", { name: /Start work/ })).toBeEnabled();
    await free.getByRole("button", { name: /Start work/ }).click();
    await expect(page.getByText("Asked the orchestrator to start github:octo/app#12")).toBeVisible();
    await expect(free.getByRole("button", { name: /Asked/ })).toBeDisabled();
    await shoot(page, "t22-issues-asked", scheme, who);
  }
});

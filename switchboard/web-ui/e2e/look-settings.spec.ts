import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// Pair Task 24: Chat's Decisions tab and Settings -> Integrations.
// tests/e2e/look_server.py seeds both (POST /_test/settings_world).
//
// Ways it can fail, written first:
// 1. the Decisions tab empty with seeded events (or listing the dashboard's
//    own task);
// 2. /settings/connections not redirecting to Integrations;
// 3. a server's name, a task title or a note rendered as HTML;
// 4. sideways scroll on a phone, or an axe failure, light or dark.

needChromium();

type Ids = { task: string; plain: string; dashboard: string; escalated_task: string };

test("Chat's Decisions tab lists what the orchestrator did, as text", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = await seed<Ids>(request, "/_test/settings_world");
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/chat");
    const tablist = page.getByRole("tablist", { name: "Chat views" });
    await expect(tablist.getByRole("tab", { name: "Chat" })).toHaveAttribute("aria-selected", "true");
    await tablist.getByRole("tab", { name: "Decisions" }).click();
    await expect(page).toHaveURL(/tab=decisions/);

    const list = page.getByRole("list", { name: "Decisions" });
    const rows = list.getByRole("listitem");
    // 1. newest first: the escalation, then the plain draft, then the delivery
    await expect(rows).toHaveCount(3);
    await expect(rows.nth(0)).toContainText("Escalated: Core cannot run **pnpm** here");
    await expect(rows.nth(1)).toContainText("Created a task: Tidy the README");
    await expect(rows.nth(2)).toContainText("Created a delivery: Add dark mode");
    await expect(list).not.toContainText("My own task");
    // 3. markup is text: no element from the hostile title or note
    await expect(list.locator("img, strong, script")).toHaveCount(0);
    await expect(rows.nth(0).getByRole("link", { name: "Open task" })).toHaveAttribute(
      "href",
      `/app/tasks/${ids.escalated_task}`,
    );
    await checkPage(page, `decisions-${scheme}`);
    await shoot(page, "t24-decisions", scheme, who);

    // the task link opens that task
    await rows.nth(2).getByRole("link", { name: "Open task" }).click();
    await expect(page).toHaveURL(new RegExp(`/tasks/${ids.task}$`));

    // the tab is a URL: back on Chat by default
    await page.goto("/app/chat");
    await expect(page.getByRole("tab", { name: "Chat" })).toHaveAttribute("aria-selected", "true");
  }
});

test("Settings -> Integrations: GitHub checks, Telegram and MCP; Connections redirects", async ({
  page,
  request,
}, info) => {
  const who = info.project.name;
  await seed<Ids>(request, "/_test/settings_world");
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    // 2. the old page is gone: its URL lands on Integrations
    await page.goto("/app/settings/connections");
    await expect(page).toHaveURL(/\/settings\/integrations$/);
    await expect(page.getByRole("heading", { level: 1, name: "Integrations" })).toBeVisible();

    const repos = page.getByRole("table", { name: "GitHub repository checks" });
    await expect(repos).toContainText("octo/app");
    await expect(repos).toContainText("Can push");
    await expect(repos).toContainText("Not protected");

    const mcp = page.getByRole("table", { name: "MCP servers" });
    // 3. a hostile server name never becomes an element (the server also strips tags)
    await expect(mcp.getByRole("row", { name: /docs/ })).toContainText("Pinned");
    await expect(mcp).not.toContainText("onerror");
    await expect(mcp.locator("img")).toHaveCount(0);
    const analytics = mcp.getByRole("row", { name: /analytics/ });
    await expect(analytics).toContainText("Pinned");
    await expect(analytics).not.toContainText("never");
    await expect(mcp.getByRole("row", { name: /\bdb\b/ })).toContainText("Not pinned");

    await expect(page.getByRole("heading", { level: 2, name: "Telegram" })).toBeVisible();
    await expect(page.getByText("Telegram isn't set up.")).toBeVisible();
    await expect(page.getByRole("link", { name: /agent accounts/ })).toHaveAttribute(
      "href",
      "/app/settings/accounts",
    );
    await checkPage(page, `integrations-${scheme}`);
    await shoot(page, "t24-integrations", scheme, who);
  }
});

import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// 049 Task 12 (spec 2026-11-03-049 §9, §11): an MCP server the orchestrator
// drafted, on its card in Chat: fill the key, approve, the card is gone and
// Settings -> Integrations lists it. Each project reads its own row
// (tests/e2e/look_server.py, /_test/mcp_install_world).
//
// Ways it can fail, written first:
// 1. the key's field shows what is typed, or keeps the value after Save;
// 2. Approve offered before the check (or missing after it);
// 3. the card stays after Approve, or Integrations does not list the server;
// 4. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

type Ids = Record<"id" | "name", string>;

test("install an MCP server from its card", async ({ page, request }, info) => {
  const who = info.project.name;
  const s = (await seed<Record<string, Ids>>(request, "/_test/mcp_install_world"))[who]!;
  // Integrations' GitHub checks are cached per daemon: seed their world first
  // so look-settings, run after this spec, reads the same rows.
  await seed(request, "/_test/settings_world");
  await page.emulateMedia({ colorScheme: "dark" });
  await page.goto("/app/chat");
  const card = page.locator(`[data-mcp-install-id="${s.id}"]`);
  await expect(card).toContainText(`Install ${s.name} for the orchestrator`);
  await expect(card).toContainText("https://mcp.sentry.dev/mcp");
  await expect(card.getByRole("button", { name: "Approve" })).toHaveCount(0);
  const field = card.getByLabel("Authorization");
  await expect(field).toHaveAttribute("type", "password");
  await checkPage(page, `mcp card dark ${who}`);
  await shoot(page, "mcp-install-card", "dark", who);

  await field.fill("Bearer sk-look-secret");
  await card.getByRole("button", { name: "Save" }).click();
  await expect(card).toContainText("search runs without asking");
  await expect(card).toContainText("create_issue asks");
  await expect(field).toHaveValue("");
  await expect(page.locator("body")).not.toContainText("sk-look-secret");
  await page.emulateMedia({ colorScheme: "light" });
  await checkPage(page, `mcp card ready light ${who}`);
  await shoot(page, "mcp-install-ready", "light", who);

  await card.getByRole("button", { name: "Approve" }).click();
  await expect(card).toHaveCount(0);

  await page.goto("/app/settings/integrations");
  const table = page.getByRole("table", { name: "Servers installed from chat" });
  const row = table.getByRole("row").filter({ hasText: s.name });
  await expect(row).toContainText("the orchestrator");
  await checkPage(page, `mcp integrations light ${who}`);
});

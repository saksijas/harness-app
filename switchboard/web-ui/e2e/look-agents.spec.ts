import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// 048 Task 6 (spec 2026-11-03-048-050 §3.6, §8 Look): the All agents tab and
// one agent's view with an ask thread. Each project reads its own rows
// (tests/e2e/look_server.py, /_test/agents_world).
//
// Ways it can fail, written first:
// 1. /agents does not open All agents, or this project's run is not listed;
// 2. the short runs are not folded, or open by default;
// 3. the agent view misses its transcript, its ask thread, or the Ask
//    composer (with "The agent is not interrupted.");
// 4. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

type Ids = Record<"run" | "title" | "ask" | "judge", string>;

test("All agents and an agent with an ask thread", async ({ page, request }, info) => {
  const who = info.project.name;
  const s = (await seed<Record<string, Ids>>(request, "/_test/agents_world"))[who]!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    // 1, 2. the list
    await page.goto("/app/agents");
    await expect(page.getByRole("heading", { level: 1, name: "All agents" })).toBeVisible();
    const tabs = page.getByRole("navigation", { name: "Runs sections" }) // 086 T4;
    await expect(tabs.getByRole("link", { name: "All agents" })).toHaveAttribute("aria-current", "page");
    const row = page.getByRole("list", { name: "Agents" }).getByRole("link", { name: new RegExp(s.title) });
    await expect(row).toBeVisible();
    await expect(row).toContainText("Task · code");
    const fold = page.locator("details.agent-short");
    await expect(fold).not.toHaveAttribute("open", "");
    await expect(fold.locator("summary")).toContainText(/Short runs \(\d+\)/);
    await checkPage(page, `agents list ${scheme} ${who}`);
    await shoot(page, "agents-list", scheme, who);

    // 3. the agent's view
    await row.click();
    await expect(page).toHaveURL(new RegExp(`/agents/${s.run}$`));
    await expect(page.getByRole("heading", { level: 1, name: s.title })).toBeVisible();
    await expect(page.getByRole("log", { name: "Transcript" })).toContainText("Split push in two");
    const asks = page.getByRole("region", { name: "Asks" });
    await expect(asks).toContainText("Ask: What did you change?");
    await expect(asks.getByRole("log")).toContainText("enqueue");
    await expect(page.getByText("The agent is not interrupted.")).toBeVisible();
    await expect(page.getByRole("textbox", { name: "Ask about this agent" })).toBeVisible();
    await checkPage(page, `agent view ${scheme} ${who}`);
    await shoot(page, "agents-view", scheme, who);
  }
});

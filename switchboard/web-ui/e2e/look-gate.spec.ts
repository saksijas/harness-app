import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// 034 Task 7 (spec 2026-11-03-034 UI): the Gate tile on Home and the Gate
// tab, at phone and desktop width, dark and light. One gate for both
// projects (tests/e2e/look_server.py, /_test/gate_world): G1 and G2 passed,
// G3 failed, a week of interrupts with one day over the target. Nothing is
// recorded here (the gate is shared), the form is only shown.
//
// Ways it can fail, written first:
// 1. the tile is missing, its k/n is wrong, or the 7 days or the target are
//    missing;
// 2. the tile's link does not open the Gate tab, or the tab is not current;
// 3. a check's how, latest result or record form is missing;
// 4. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

test("the Gate tile and the Gate tab", async ({ page, request }, info) => {
  const who = info.project.name;
  const s = (await seed<Record<string, Record<string, string>>>(request, "/_test/gate_world")).gate!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/");
    const tile = page.getByRole("region", { name: "Gate" });
    await expect(tile).toBeVisible();
    await expect(tile).toContainText(`Gate ${s.passed}/${s.total}`);
    await expect(tile).toContainText("target ≤ 5");
    const week = tile.getByRole("list", { name: "Interrupts, last 7 days" });
    await expect(week.getByRole("listitem")).toHaveCount(7);
    await expect(week.locator("li[data-over]")).not.toHaveCount(0);
    await tile.scrollIntoViewIfNeeded();
    await checkPage(page, `gate tile ${scheme} ${who}`);
    await shoot(page, "gate-home", scheme, who);

    await tile.getByRole("link", { name: "Open the gate" }).click();
    await expect(page).toHaveURL(/\?view=gate$/);
    const tabs = page.getByRole("navigation", { name: "Home sections" });
    await expect(tabs.getByRole("link", { name: "Gate" })).toHaveAttribute("aria-current", "page");
    await expect(page.getByRole("heading", { name: "Gate", level: 1 })).toBeVisible();
    const g3 = page.getByRole("listitem", { name: /G3 Agents/ });
    await expect(g3).toContainText("Fail");
    await expect(g3).toContainText("Ask on a live builder never answered");
    await expect(g3.getByRole("button", { name: "Record" })).toBeVisible();
    const g2 = page.getByRole("listitem", { name: /G2 Chat sessions/ });
    await expect(g2).toContainText("by the orchestrator via chat");
    await expect(g2.getByRole("link", { name: "evidence" })).toBeVisible();
    await expect(page.getByRole("listitem", { name: /L3-030/ })).toContainText("Not recorded yet.");
    await checkPage(page, `gate page ${scheme} ${who}`);
    await shoot(page, "gate-page", scheme, who);
  }
});

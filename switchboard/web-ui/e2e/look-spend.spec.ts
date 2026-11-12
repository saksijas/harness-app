import { expect, test } from "@playwright/test";
import { checkPage, needChromium, shoot } from "./look";

// 056 Task 7 (spec 2026-11-03-056 D8, D10, D12): Agents → Spend and Home's
// Spend card, at phone and desktop width, dark and light. The world
// (tests/e2e/look_server.py, /_test/spend_world) seeds today's usage, a $5
// daily cap with its hold and frugal mode; /_test/spend_off lifts them at the
// end, so the specs after this one see no hold.
//
// Ways it can fail, written first:
// 1. the Spend tab is missing from the Agents tabs, or not current on /agents/spend;
// 2. totals, top spenders (with agent and task links), by role, by account
//    or the 7-day trend are missing; an unpriced row shows $0;
// 3. Home's card misses the hold and Lift, today against the cap, or the
//    budget mode switch (frugal checked, "Use config" offered);
// 4. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

test("Spend tab and Home's Spend card", async ({ page, request }, info) => {
  const who = info.project.name;
  expect((await request.post("/_test/spend_world", { data: {} })).ok()).toBeTruthy();
  try {
    for (const scheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.goto("/app/agents/spend");
      await expect(page.getByRole("heading", { level: 1, name: "Spend" })).toBeVisible();
      const tabs = page.getByRole("navigation", { name: "Runs sections" }) // 086 T4;
      await expect(tabs.getByRole("link", { name: "Spend" })).toHaveAttribute("aria-current", "page");
      await expect(tabs.getByRole("link", { name: "All agents" })).not.toHaveAttribute("aria-current", "page");
      const top = page.getByRole("list", { name: "Top spenders" });
      const first = top.getByRole("listitem").first();
      await expect(first).toContainText("Add login with a very long title");
      await expect(first.getByRole("link", { name: "task" })).toHaveAttribute("href", /\/tasks\/t_/);
      await expect(top.getByRole("listitem").filter({ hasText: "Review the login" })).toContainText("no price");
      await expect(top).toContainText("Orchestrator chat");
      await expect(page.getByRole("region", { name: "By role" })).toBeVisible();
      await expect(page.getByRole("region", { name: "By account" })).toContainText("codex-a");
      await expect(page.getByRole("list", { name: "Last 7 days" }).getByRole("listitem")).toHaveCount(7);
      await checkPage(page, `spend ${scheme} ${who}`);
      await shoot(page, "spend-tab", scheme, who);

      await page.goto("/app/");
      const card = page.getByRole("region", { name: "Spend" });
      await expect(card).toBeVisible();
      await expect(card.getByRole("status")).toContainText("Daily spend cap $5.00 reached");
      await expect(card.getByRole("button", { name: "Lift" })).toBeVisible();
      await expect(card).toContainText(/of \$5\.00/);
      await expect(card.getByRole("radio", { name: "Frugal" })).toBeChecked();
      await expect(card.getByRole("button", { name: "Use config" })).toBeVisible();
      await card.scrollIntoViewIfNeeded();
      await checkPage(page, `spend card ${scheme} ${who}`);
      await shoot(page, "spend-home", scheme, who);
    }
  } finally {
    await request.post("/_test/spend_off", { data: {} });
  }
});

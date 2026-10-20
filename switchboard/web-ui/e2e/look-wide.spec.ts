import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, seed } from "./look";

// CLI Chat Task 1: every page uses the full width; only prose keeps a measure
// (--measure: 120ch). Design: docs/superpowers/specs/2026-10-20-cli-style-
// full-width-dashboard-design-chat-every-page.md §3.1; plan:
// docs/superpowers/plans/2026-10-20-cli-chat-delivery-2.md. The world is
// tests/e2e/look_server.py /_test/cli_chat_world (it calls chat_world, which
// seeds board_world). /inbox redirects to Home, so Home stands for it. The
// name sorts after look-cli-chat.spec.ts.
//
// Ways it can fail, written first:
// 1. a page keeps a max-width and centres (dark margins on a 2560px screen);
// 2. prose runs the full width (no measure), or code blocks and tables are
//    capped with it;
// 3. a long word, URL or path makes a page scroll sideways once nothing caps it;
// 4. the task page's sticky Details panel grows past the screen;
// 5. a phone page changes (it scrolls sideways or breaks axe).

needChromium();

const WIDE = { width: 2560, height: 1200 };

/** The gap between the right edge of main's widest child and the window. */
async function rightGap(page: Page): Promise<number> {
  return page.evaluate(() => {
    const kids = [...document.querySelector("main")!.children].filter((e) => e.getBoundingClientRect().width > 0);
    return window.innerWidth - Math.max(...kids.map((e) => e.getBoundingClientRect().right));
  });
}

/** The first prose paragraph's computed max-width and --measure in its own
 * font (a probe in the same parent), and the max-width of a code block. */
async function measures(page: Page): Promise<{ prose: number; measure: number; pre: string | null }> {
  return page.evaluate(() => {
    const p = document.querySelector<HTMLElement>(".markdown > p")!;
    const probe = document.createElement("p");
    probe.style.cssText = "position:absolute;visibility:hidden;margin:0;padding:0;width:var(--measure)";
    p.parentElement!.append(probe);
    const measure = probe.getBoundingClientRect().width;
    probe.remove();
    const pre = document.querySelector(".markdown > pre");
    return {
      prose: parseFloat(getComputedStyle(p).maxWidth),
      measure,
      pre: pre ? getComputedStyle(pre).maxWidth : null,
    };
  });
}

test("every page uses the full width; prose keeps its measure", async ({ page, request }, info) => {
  const who = info.project.name;
  await seed(request, "/_test/cli_chat_world");
  const board = (await seed<Record<string, Record<string, string>>>(request, "/_test/board_world"))[who]!;
  const routes = [
    "/",
    "/tasks",
    `/tasks/${board.building}`,
    "/runs/r_chat_grant",
    "/issues",
    "/worktrees",
    "/settings/general",
    "/chat",
  ];
  if (who === "desktop") await page.setViewportSize(WIDE);
  for (const route of routes) {
    await page.goto(`/app${route}`);
    await expect(page.locator("main > *").first()).toBeVisible();
    await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
    await checkPage(page, `wide ${route} ${who}`); // 3, 5
    if (who !== "desktop") continue;
    expect(await rightGap(page), `${route}: right margin`).toBeLessThanOrEqual(24 + 2); // 1
    if (route === "/chat") {
      await expect(page.locator(".markdown > p").first()).toBeAttached();
      const got = await measures(page);
      expect(Math.abs(got.prose - got.measure), "chat prose is capped at --measure").toBeLessThanOrEqual(1); // 2
      expect(got.pre, "a code block is not capped (100% is its overflow guard)").toMatch(/^(none|100%)$/); // 2
    }
    if (route.startsWith("/tasks/")) {
      const bottom = await page.locator(".details-panel").first().evaluate((e) => e.getBoundingClientRect().bottom);
      expect(bottom, "Details fits the screen").toBeLessThanOrEqual(WIDE.height); // 4
    }
    const name = route === "/" ? "home" : route.slice(1).split("/")[0];
    await page.screenshot({ path: `e2e/screens/look-cli-wide-${name}${route.startsWith("/tasks/") ? "-task" : ""}-desktop.png` });
  }
});

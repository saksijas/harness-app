import { expect, test, type Locator, type Page } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// Pair Task 26: Chat's question cards are one row each, and the thread is
// denser. The world is tests/e2e/look_server.py /_test/chat_world (eight plain
// messages, then the board's two plan approvals plus three more, one with a
// very long title, then one run permission request) on top of /_test/board_world.
//
// Ways it can fail, written first:
// 1. no compact row, or the kind heading ("Plan approval") still on screen;
// 2. Review points anywhere but /tasks/<id>/plan;
// 3. a row that will not expand or collapse, or loses the plan link inside;
//    the same for a run's permission request (Allow on the row, Deny inside);
//    Allow offered on a command the row cuts off (it must be Review);
// 4. the long title makes a phone scroll sideways;
// 5. a tap target under 44px on touch (CLI Chat Task 5: desktop rows are 32px);
// 6. the dock shows a full card (not one row), or its arrows leave it stale;
// 7. fewer rows on screen than before (1 on desktop, 0 on a phone: the
//    numbers this task started from).

needChromium();

// 048 Task 8: this spec pins look B (the hybrid look); the terminal look has
// its own spec (look-terminal), and auto would make a desktop terminal.
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("sb.look", "hybrid"));
});

type Board = Record<"approval" | "building" | "child" | "merged" | "draft" | "focus", string>;

/** Rows (messages, cards, notices) wholly inside the thread's scroll box,
 * counted from the last chatter message ("Two plans are waiting...") down, so
 * the count does not depend on what the other Look specs add after it. */
async function rowsVisible(page: Page): Promise<number> {
  await page.locator(".chat-scroll").evaluate((e) => {
    const start = [...e.querySelectorAll("li.msg")].find((li) => li.textContent?.includes("Two plans are waiting"))!;
    const below = e.getBoundingClientRect().top + 44; // the sticky day header
    e.scrollTop += start.getBoundingClientRect().top - below;
  });
  return page.evaluate(() => {
    const box = document.querySelector(".chat-scroll")!.getBoundingClientRect();
    return [...document.querySelectorAll(".messages > li.msg, .messages > li.approval-item, .messages > li.notice-row")].filter(
      (li) => {
        const r = li.getBoundingClientRect();
        return r.height > 0 && r.top >= box.top - 1 && r.bottom <= box.bottom + 1;
      },
    ).length;
  });
}

test("Chat: compact question rows, one Review link, expand and collapse, a denser thread", async ({ page, request }, info) => {
  const who = info.project.name;
  await seed(request, "/_test/chat_world"); // before the board: the chatter comes first
  const ids = (await seed<Record<string, Board>>(request, "/_test/board_world"))[who]!;
  const chat = await seed<Record<string, { task: string; title: string }>>(request, "/_test/chat_world");
  const sizes = { phone: 3, desktop: 5 }[who as "phone" | "desktop"]; // rows that must fit (7)

  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/chat");
    await expect(page.getByRole("heading", { level: 1, name: "Orchestrator" })).toBeVisible();
    // 1. a compact row for this world's plan approval, and no kind heading anywhere
    const row = page.locator(`.question-wrap:has(.compact-row) .action-card`, { hasText: `Approve the login for ${who}` });
    await expect(row).toBeVisible();
    await expect(page.getByRole("heading", { name: "Plan approval" })).toHaveCount(0);
    await expect(page.getByText("Plan approval", { exact: true })).toHaveCount(0);
    await expect(row.getByRole("img", { name: "Plan approval" })).toHaveAttribute("title", "Plan approval");
    // 2. Review goes to the plan page
    const review = row.getByRole("link", { name: /Review the plan/ });
    await expect(review).toHaveText("Review →");
    await expect(review).toHaveAttribute("href", new RegExp(`/tasks/${ids.approval}/plan$`));
    // 3. expand and collapse in place
    const toggle = row.locator(".compact-toggle");
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(row.getByRole("link", { name: /Open the plan/ })).toHaveCount(0);
    await toggle.click();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");
    await expect(row.getByRole("link", { name: /Open the plan/ })).toHaveAttribute("href", new RegExp(`/tasks/${ids.approval}/plan$`));
    await toggle.press("Enter");
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(row.getByRole("link", { name: /Open the plan/ })).toHaveCount(0);

    // 3b. a run's permission request is one row too. The row shows the command
    // in monospace; Allow only if all of it shows, else Review (never Allow on a
    // cut command). Deny and the full command only once the row is open.
    const cutOf = (g: Locator) => g.locator(".compact-text").evaluate(
        (e) => [e, ...e.querySelectorAll(".compact-sub")].some((x) => x.scrollWidth > x.clientWidth),
      );
    const short = page.locator(".approval-wrap", { hasText: "Push the branch for chat" });
    const longRow = page.locator(".approval-wrap", { hasText: "Run the long script" });
    for (const g of [short, longRow]) {
      await expect(g.locator(".compact-row")).toBeVisible();
      await expect(g.getByRole("img", { name: "Permission" })).toBeVisible();
      await expect(g.locator("code.compact-code")).toBeVisible();
    }
    await expect(short.locator("code.compact-code")).toContainText("git push");
    expect(await cutOf(longRow), "the long command is cut").toBe(true);
    await expect(longRow.getByRole("button", { name: "Review" })).toBeVisible();
    await expect(longRow.getByRole("button", { name: "Allow" })).toHaveCount(0);
    // the short one follows the same rule, whatever the width
    const shortCut = await cutOf(short);
    await expect(short.getByRole("button", { name: shortCut ? "Review" : "Allow" })).toBeVisible();
    await expect(short.getByRole("button", { name: shortCut ? "Allow" : "Review" })).toHaveCount(0);
    if (who === "desktop") expect(shortCut, "git push fits a desktop row").toBe(false);
    // an edit carries its diff, which the row cannot show: Review only, however short
    const edit = page.locator(".approval-wrap", { hasText: "Edit the app for chat" });
    await expect(edit.locator("code.compact-code")).toContainText("/src/app.py");
    await expect(edit.getByRole("button", { name: "Review" })).toBeVisible();
    await expect(edit.getByRole("button", { name: "Allow" })).toHaveCount(0);
    await edit.locator(".compact-toggle").click();
    await expect(edit.locator("pre.input")).toContainText("x = 2");
    await expect(edit.getByRole("button", { name: "Allow" })).toBeVisible();
    await edit.locator(".compact-toggle").click();
    // fix 4: an edit of a bare file name ("a.py", no "/") is Review only too, and names the file
    const bare = page.locator(".approval-wrap", { hasText: "Edit a bare file" });
    await expect(bare.locator("code.compact-code")).toHaveText("a.py");
    await expect(bare.getByRole("button", { name: "Review" })).toBeVisible();
    await expect(bare.getByRole("button", { name: "Allow" })).toHaveCount(0);
    // open the long one: the whole command, Deny, and the full card's Allow
    const gtoggle = longRow.locator(".compact-toggle");
    await gtoggle.click();
    await expect(gtoggle).toHaveAttribute("aria-expanded", "true");
    await expect(longRow.getByRole("button", { name: "Deny" })).toBeVisible();
    await expect(longRow.locator("pre.input")).toContainText("test_module_29.py");
    await expect(longRow.getByRole("button", { name: "Allow" })).toBeVisible();
    await gtoggle.click();
    await expect(longRow.getByRole("button", { name: "Deny" })).toHaveCount(0);

    // 4. the long title never scrolls the page, the thread or a row sideways
    const long = page.locator(".compact-row", { hasText: chat.long!.title.slice(0, 20) });
    await expect(long).toBeVisible();
    const over = await page.evaluate(
      () => [document.documentElement, document.querySelector(".chat-scroll")!].some((e) => e.scrollWidth > e.clientWidth),
    );
    expect(over, "sideways scroll").toBe(false);

    // 5. tap targets (touch only: desktop controls are 32px, P2e Task 1 / CLI Chat Task 5)
    if (who === "phone") {
      const small = await page.evaluate(() =>
        [...document.querySelectorAll(".compact-action, .compact-toggle, .dock-steps button")]
          .map((e) => e.getBoundingClientRect())
          .filter((r) => r.height < 44 || r.width < 44).length,
      );
      expect(small, "tap targets under 44px").toBe(0);
    }
    // end CLI Chat Task 5

    // 6. the dock is one row with a counter and arrows, not a full card
    const dock = page.getByRole("region", { name: "Needs your answer" });
    await expect(dock.locator(".compact-row")).toHaveCount(1);
    await expect(dock.locator(".action-choices, .action-body")).toHaveCount(0);
    // (the other Look specs seed more questions first: N is at least our five)
    const count = dock.getByTestId("dock-count");
    await expect(count).toHaveText(/^1 of (\d+)/);
    expect(Number(/of (\d+)/.exec((await count.textContent())!)![1])).toBeGreaterThanOrEqual(5);
    await dock.getByRole("button", { name: "Next decision" }).click();
    await expect(count).toHaveText(/^2 of \d+/);
    await dock.getByRole("button", { name: "Previous decision" }).click();
    await expect(count).toHaveText(/^1 of \d+/);

    // 7. density, and the page is clean
    const rows = await rowsVisible(page);
    expect(rows, `rows visible at ${who}`).toBeGreaterThanOrEqual(sizes);
    await checkPage(page, `chat-${scheme}`);
    await shoot(page, `t26-chat-rows${rows}`, scheme, who);
    // the same page with the first row expanded
    await toggle.click();
    await row.evaluate((e) => e.scrollIntoView({ block: "center" }));
    await shoot(page, `t26-chat-rows${rows}-expanded`, scheme, who);
    await toggle.click();
  }
});

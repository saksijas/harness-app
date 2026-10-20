import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// Pair Task 17: Home is a board of task cards, and the page reports what the
// operator looks at (POST /api/focus). Each project acts on its own tasks
// (tests/e2e/look_server.py `seed_board`).
//
// Ways it can fail, written first:
// 1. a column missing, or Idle shown by default;
// 2. a working card tinted;
// 3. the unread dot surviving a visit to the task;
// 4. focus not reported, so a plan approval on the open task still pushes;
//    or the push lost when the tab closes;
// 5. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

type Ids = Record<"approval" | "building" | "child" | "merged" | "draft" | "focus", string>;

test("the board: columns, Show idle, tints and the unread dot", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed<Record<string, Ids>>(request, "/_test/board_world"))[who]!;
  const card = (name: RegExp) => page.getByRole("article", { name });
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/");
    // 1. three columns; Idle only behind Show idle
    for (const name of ["Needs you", "Working", "Done"]) await expect(page.getByRole("region", { name })).toBeVisible();
    await expect(page.getByRole("region", { name: "Idle" })).toHaveCount(0);
    const needs = page.getByRole("region", { name: "Needs you" });
    const approval = needs.getByRole("article", { name: new RegExp(`Approve the login for ${who}`) });
    await expect(approval).toHaveAttribute("data-tint", "attention");
    await expect(approval.locator(".button-primary")).toHaveCount(1);
    // 2. working: no tint; its review helper folded under it
    const building = page.getByRole("region", { name: "Working" }).getByRole("article", { name: new RegExp(`Build the report for ${who}`) });
    await expect(building).not.toHaveAttribute("data-tint", /.+/);
    await expect(building.getByText("1 agent")).toBeVisible();
    await expect(card(new RegExp(`Review helper for ${who}`))).toHaveCount(0);
    const merged = page.getByRole("region", { name: "Done" }).getByRole("article", { name: new RegExp(`Ship the receipts for ${who}`) });
    await expect(merged).toHaveAttribute("data-tint", "success");
    await expect(merged.getByRole("img", { name: "Unread" })).toBeVisible();
    await checkPage(page, `home-${scheme}`);
    await shoot(page, "t17-home", scheme, who);
  }
  await page.getByRole("button", { name: "Show idle" }).click();
  const idle = page.getByRole("region", { name: "Idle" });
  await expect(idle).toBeVisible();
  await expect(idle.getByRole("article", { name: new RegExp(`Tidy the docs for ${who}`) })).not.toHaveAttribute("data-tint", /.+/);
  await checkPage(page, "home-idle");
  await shoot(page, "t17-home-idle", "light", who);
  // 3. open the unread Done card's task, come back: its dot is gone
  await card(new RegExp(`Ship the receipts for ${who}`)).getByRole("link", { name: new RegExp(`Ship the receipts for ${who}`) }).click();
  await expect(page).toHaveURL(new RegExp(`/app/tasks/${ids.merged}$`));
  await expect
    .poll(async () => (await (await request.get(`/api/tasks/${ids.merged}/card`)).json()).unread)
    .toBe(false);
  await page.goto("/app/");
  await expect(page.getByRole("region", { name: "Idle" })).toBeVisible(); // Show idle remembered
  const read = page.getByRole("region", { name: "Done" }).getByRole("article", { name: new RegExp(`Ship the receipts for ${who}`) });
  await expect(read).toBeVisible();
  await expect(read.getByRole("img", { name: "Unread" })).toHaveCount(0);
});

test("focus: no push while the plan-approval task is open; one push when the tab closes", async ({ browser, request }, info) => {
  const ids = (await seed<Record<string, Ids>>(request, "/_test/board_world"))[info.project.name]!;
  const pushes = async () => (await (await request.get(`/_test/pushes?task_id=${ids.focus}`)).json()) as {
    held: boolean; sent: number; messages: number; focused: string[];
  };
  const context = await browser.newContext();
  const page = await context.newPage();
  await page.goto(`/app/tasks/${ids.focus}`);
  await expect.poll(async () => (await pushes()).focused).toContain(ids.focus);
  const before = (await pushes()).messages;
  const asked = await request.post("/_test/board_ask", { data: { task_id: ids.focus } });
  expect(asked.ok()).toBeTruthy();
  // 4. held while the operator has the task open, never sent
  await expect.poll(async () => (await pushes()).held).toBe(true);
  await page.waitForTimeout(1500);
  expect(await pushes()).toMatchObject({ held: true, sent: 0, messages: before });
  // 4. the tab closes: the stream ends, its focus goes, the push is sent once
  await context.close();
  await expect.poll(async () => (await pushes()).sent, { timeout: 20_000 }).toBe(1);
  const after = await pushes();
  expect(after.held).toBe(false);
  expect(after.messages).toBe(before + 1);
});

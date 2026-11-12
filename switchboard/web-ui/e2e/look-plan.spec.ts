import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// plan view (spec 2026-11-04-composed-plan-view): a composed task's plan,
// read from its plan question before Approve. Each project acts on its own
// task: two versions, v2's question pending (tests/e2e/look_server.py).
//
// Ways it can fail, written first (spec §5):
// 1. the page shows another version than the one asked about;
// 3. the plan's markup (<script>, <img onerror>, a javascript: link) reaches
//    the DOM as HTML;
// 5. v1 missing from the versions, or shown as approved or with the actions;
// 7. the question card has no link, or it opens "not a delivery";
// (086 T9: the plan page's decision is the plan gate bar, not the card)
// 8. at 390 px the page scrolls sideways (a wide table), or a tap target is
//    under 44 px; an axe failure;
// 9. a stale version URL crashes the page.

needChromium();

type Plan = Record<"task" | "question", string>;

test("a composed task's plan: read it from the question, switch versions, approve", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed<Record<string, Plan>>(request, "/_test/plan_world"))[who]!;

  // 7. the question card links the whole plan
  await page.goto(`/app/questions/${ids.question}`);
  const card = page.getByRole("article", { name: "Plan approval question" });
  await card.getByRole("link", { name: "Read the whole plan" }).click();
  await expect(page).toHaveURL(new RegExp(`/app/tasks/${ids.task}/plan$`));
  await expect(page.getByText("This task is not a delivery.")).toHaveCount(0);

  // 1. v2, asked, with its rendered text
  await expect(page.getByRole("heading", { level: 1, name: "Plan v2" })).toBeVisible();
  const facts = page.locator(".plan-facts");
  await expect(facts.getByText("v2 of 2")).toBeVisible();
  await expect(facts.getByText("Waiting for you")).toBeVisible();
  const md = page.locator(".markdown");
  await expect(md.getByRole("heading", { name: "Steps" })).toBeVisible();
  await expect(md.locator("table")).toBeVisible();
  await expect(md.locator("pre")).toContainText("def login(user: str");
  // 3. the markup is text: no script, image or javascript: anchor
  await expect(md.getByText("<script>alert(1)</script>", { exact: false })).toBeVisible();
  await expect(md.locator("script, img")).toHaveCount(0);
  await expect(page.locator("img[onerror], a[href^='javascript:']")).toHaveCount(0);
  await expect(md.getByRole("link")).toHaveCount(0);
  // 8. no sideways scroll; the actions come after the text
  const fits = await page.evaluate(() => document.scrollingElement!.scrollWidth <= window.innerWidth);
  expect(fits, "the page scrolls sideways").toBe(true);
  // 086 T9: the decision moved from the question card after the text to the
  // plan gate bar (086 T1): Approve arms once the end of the plan was on screen
  const bar = page.getByRole("group", { name: "Plan decision" });
  await expect(bar.getByRole("button", { name: /approve/i })).toBeVisible();
  await expect(page.getByRole("article", { name: "Plan approval question" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Read the whole plan" })).toHaveCount(0);
  await checkPage(page, "plan-v2");
  await shoot(page, "plan-v2", "dark", who);

  // 5. v1, from the folded version list: replaced, no actions
  const versions = page.getByRole("button", { name: /Versions/ });
  await expect(versions).toHaveAttribute("aria-expanded", "false");
  await versions.click();
  const rows = page.locator(".plan-version-list a");
  await expect(rows).toHaveCount(2);
  for (const box of await rows.evaluateAll((els) => els.map((e) => e.getBoundingClientRect().height))) {
    expect(box).toBeGreaterThanOrEqual(44);
  }
  await page.getByRole("link", { name: /^v1/ }).click();
  await expect(page).toHaveURL(/\?version=1$/);
  await expect(page.getByRole("heading", { level: 1, name: "Plan v1" })).toBeVisible();
  await expect(facts.getByText("Replaced by v2")).toBeVisible();
  await expect(page.getByRole("button", { name: "Approve" })).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Read the latest version" })).toBeVisible();
  await checkPage(page, "plan-v1");
  await shoot(page, "plan-v1", "dark", who);

  // Back is v2 again; Approve from the bar once the end of the plan was read (086 T9)
  await page.goBack();
  await expect(page.getByRole("heading", { level: 1, name: "Plan v2" })).toBeVisible();
  await page.getByTestId("plan-end").scrollIntoViewIfNeeded();
  await bar.getByRole("button", { name: "Approve", exact: true }).click();
  await expect(facts.getByText("Approved", { exact: true })).toBeVisible();

  // after a reload: Approved, both versions still listed
  await page.reload();
  await expect(facts.getByText("Approved", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Approve" })).toHaveCount(0);
  await page.getByRole("button", { name: /Versions/ }).click();
  await expect(page.locator(".plan-version-list a")).toHaveCount(2);
  await checkPage(page, "plan-approved");
  await page.emulateMedia({ colorScheme: "light" });
  await shoot(page, "plan-approved", "light", who);

  // 9. a stale version URL says so and links the latest
  await page.goto(`/app/tasks/${ids.task}/plan?version=9`);
  await expect(page.getByRole("link", { name: "Read the latest version" })).toBeVisible();
  await expect(page.getByRole("alert")).toContainText("no such version");

  // the task page's Plan card
  await page.goto(`/app/tasks/${ids.task}`);
  const plan = page.getByRole("region", { name: "Plan", exact: true });
  await expect(plan.getByText("2 versions", { exact: false })).toBeVisible();
  await plan.getByRole("link", { name: "Open the plan" }).click();
  await expect(page).toHaveURL(new RegExp(`/app/tasks/${ids.task}/plan$`));
});

import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, test, type Page } from "@playwright/test";

// Phase 2c browser checks: where the operator sees helper agents (the task
// page's Helpers card, a helper's "Helper of" line, and an implement
// proposal as a decision on Home). Each project acts on its own rows
// (tests/e2e/p2c_world.py).
//
// Ways it can fail, written first:
// 1. the agent's brief or the helper's result is rendered as HTML or
//    Markdown (an image, a link, a script) instead of plain text;
// 2. a refused request links nowhere but shows its reason as a raw code;
// 3. a helper's task does not name its parent, or the link goes elsewhere;
// 4. the pending proposal is missing from Home's Needs you, carries the
//    agent's text in its title, or Dismiss leaves the draft behind;
// 5. any of these pages scrolls sideways or fails axe in light or dark, on a
//    phone or a desktop.

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

type Family = Record<"parent" | "review_child" | "draft" | "review" | "refused" | "proposal", string>;

const SEEDED = `test-results/p2c-seed-${process.env.SWITCHBOARD_E2E_P2C_PORT}.json`;
async function seed(request: APIRequestContext): Promise<Record<string, Family>> {
  if (existsSync(SEEDED)) return JSON.parse(readFileSync(SEEDED, "utf8"));
  const response = await request.post("/_test/helpers_world", { data: {} });
  expect(response.ok(), `helpers_world: ${response.status()}`).toBeTruthy();
  const seeded = await response.json();
  mkdirSync("test-results", { recursive: true });
  writeFileSync(SEEDED, JSON.stringify(seeded));
  return seeded;
}

/** No sideways scroll, and no serious or critical axe violation. */
async function checkPage(page: Page, name: string) {
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(sideways, `${name}: page scrolls sideways`).toBe(false);
  const { violations } = await new AxeBuilder({ page }).analyze();
  const bad = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(
    bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`),
    `${name}: axe`,
  ).toEqual([]);
}

/** This project's proposal card on Home (the other project's is on the page too). */
function proposalCard(page: Page, ids: Family) {
  return page
    .getByRole("region", { name: "Needs you" })
    .locator(`li[data-key="proposal:${ids.proposal}"]`)
    .getByRole("article", { name: "Task draft" });
}

test("the task page lists its helpers; the agents' text stays plain text", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed(request))[who]!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto(`/app/tasks/${ids.parent}`);
    const card = page.getByTestId("helpers");
    await expect(card).toBeVisible();
    const items = card.getByRole("listitem");
    await expect(items).toHaveCount(3);
    // 1. a finished review: a state in words, the commit it saw, a link to its task
    const review = items.filter({ hasText: "Review helper" });
    await expect(review).toContainText("Done");
    await expect(review).toContainText("9f3c2b1");
    await expect(review.getByRole("link", { name: "Open review helper" })).toHaveAttribute(
      "href",
      `/app/tasks/${ids.review_child}`,
    );
    // 2. a refused request: its reason in words and no link
    const refused = items.filter({ hasText: "Research helper" });
    await expect(refused).toContainText("Not started");
    await expect(refused).toContainText("This task already used its helpers.");
    await expect(refused.getByRole("link")).toHaveCount(0);
    await expect(refused).not.toContainText("limit");
    // 3. the proposal waits for the operator
    await expect(items.filter({ hasText: "Separate task" })).toContainText("Waiting for you");
    // the brief and the result: closed until asked for, then plain text
    await expect(card.locator("pre")).toHaveCount(0);
    await review.getByRole("button", { name: "Show brief and result" }).click();
    await expect(review.locator("pre code").first()).toContainText("<img src=x onerror=alert(1)>");
    await expect(review.locator("pre code").nth(1)).toContainText("**Looks fine.** <script>alert(2)</script>");
    await expect(card.locator("img, script, pre a, pre strong")).toHaveCount(0);
    await checkPage(page, `parent ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2c-parent-${scheme}-${who}.png`, fullPage: true });
  }
});

test("a helper's own task names its parent", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed(request))[who]!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto(`/app/tasks/${ids.review_child}`);
    const line = page.getByTestId("helper-of");
    await expect(line).toHaveText(`Review helper of Queue fix for ${who}`);
    await checkPage(page, `helper task ${scheme}`);
  }
  await page.getByTestId("helper-of").getByRole("link", { name: `Queue fix for ${who}` }).click();
  await expect(page).toHaveURL(new RegExp(`/app/tasks/${ids.parent}$`));
  await expect(page.getByTestId("helpers")).toBeVisible();
  // the proposal's draft says who proposed it
  await page.goto(`/app/tasks/${ids.draft}`);
  await expect(page.getByTestId("helper-of")).toHaveText(`Proposed by Queue fix for ${who}`);
});

test("a pending proposal is a decision on Home; Dismiss cancels the draft", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed(request))[who]!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/");
    const card = proposalCard(page, ids);
    await expect(card).toBeVisible();
    await expect(card.getByRole("heading", { name: "A separate task is proposed" })).toBeVisible();
    await expect(card).toContainText("Implement for Queue fix");
    await expect(card).not.toContainText("health");
    await expect(card.getByRole("button", { name: "Start" })).toHaveClass(/primary/);
    await expect(card.getByRole("button", { name: "Dismiss" })).toBeVisible();
    await checkPage(page, `home with a proposal ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p2c-home-${scheme}-${who}.png`, fullPage: true });
  }
  // Dismiss asks first; "Keep it" changes nothing.
  const card = () => proposalCard(page, ids);
  await card().getByRole("button", { name: "Dismiss" }).click();
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toContainText("Dismiss this proposal?");
  await checkPage(page, "dismiss dialog");
  await dialog.getByRole("button", { name: "Keep it" }).click();
  await expect(card()).toBeVisible();
  await card().getByRole("button", { name: "Dismiss" }).click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Dismiss" }).click();
  await expect(card()).toHaveCount(0);
  // the draft is cancelled and the parent's list says so
  await page.goto(`/app/tasks/${ids.parent}`);
  const row = page.getByTestId("helpers").getByRole("listitem").filter({ hasText: "Separate task" });
  await expect(row).toContainText("Dismissed");
  await expect(row).toContainText("You dismissed it.");
  const draft = await request.get(`/api/tasks/${ids.draft}`);
  expect((await draft.json()).status).toBe("cancelled");
});

// Fix round 1 (Ruling R11): a helper's task sits under its parent on the Tasks list.
test("the Tasks list nests helper tasks under their parent", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed(request))[who]!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/tasks?view=moving");
    const parent = page.locator(`li[data-task="${ids.parent}"]`);
    await expect(parent).toBeVisible();
    await expect(page.locator(`li[data-task="${ids.review_child}"]`)).toHaveCount(0);
    const toggle = parent.getByRole("button", { name: /helper tasks?$/ });
    await toggle.click();
    const child = parent.locator(`li[data-task="${ids.review_child}"]`);
    await expect(child).toContainText("Helper");
    await checkPage(page, `tasks nested ${scheme}`);
    await toggle.click();
    await expect(child).toHaveCount(0);
  }
});

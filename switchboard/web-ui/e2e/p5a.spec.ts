import { existsSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, test, type Page } from "@playwright/test";

// Phase 5a browser checks: the Improve page (Settings > Improve) at phone and
// desktop width, against the M2b world with the ideas seeded
// (tests/e2e/p5a_server.py).
//
// Ways it can fail, written first:
// 1. Start on a prompt idea goes through without the second question, or
//    "Not now" still starts it;
// 2. Dismiss is not undoable, or never reaches the server, or a dismissed idea
//    comes back on reload;
// 3. Save writes the wrong text, or a saved list is gone after a reload;
// 4. a helper's title is drawn as markup (a <b> in a title is a real element);
// 5. the page scrolls sideways at phone width, a button is under 44px on
//    touch, or axe finds a serious problem, in light or dark;
// 6. the page uses an internal word (finding, fingerprint, persona).

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

async function control<T>(request: APIRequestContext, path: string, data: unknown = {}): Promise<T> {
  const response = await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()}`).toBeTruthy();
  return response.json() as Promise<T>;
}
async function serverState(request: APIRequestContext): Promise<{ ideas: string[][]; bucket: string }> {
  const response = await request.get("/_test/improve_state");
  expect(response.ok()).toBeTruthy();
  return response.json();
}
const stateOf = (s: { ideas: string[][] }, title: string) => s.ideas.find(([t]) => t === title)?.[1];

/** No sideways scroll, and no serious or critical axe violation. */
async function checkPage(page: Page, name: string) {
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(sideways, `${name}: page scrolls sideways`).toBe(false);
  // P5a final: axe reads a toast mid-fade (sonner's 400ms opacity) as low contrast.
  await page.waitForFunction(() => document.getAnimations().every((a) => a.playState !== "running"));
  const { violations } = await new AxeBuilder({ page }).analyze();
  const bad = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(
    bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`),
    `${name}: axe`,
  ).toEqual([]);
}

const SCRIPT = "Turn the repeated test command into a script";
const PROMPT = "Tell agents to ask before changing shared files";
const DOC = "Try a lockfile audit tool";
const MARKUP = "The word worktree is unexplained";
const CACHE = "Cache the slow dependency install";

const card = (page: Page, title: string) => page.getByRole("article", { name: title });

test("Improve: bucket list, start, the second yes, dismiss, paste, this week", async ({ page, request }, info) => {
  const project = info.project.name;
  const steps: Record<string, unknown>[] = [];
  await control(request, "/_test/improve_world");
  await page.goto("/app/settings/improve");
  await expect(page.getByRole("heading", { level: 1, name: "Improve" })).toBeVisible();
  await expect(card(page, SCRIPT)).toBeVisible();
  await expect(page.getByText("Loading")).toHaveCount(0);

  // First look: the sections, the plain words, the markup title as text.
  const sections = await page.locator("main h2").allTextContents();
  const groups = await page.locator("main h3").allTextContents();
  const body = (await page.locator("main").innerText()).toLowerCase();
  for (const word of ["finding", "fingerprint", "persona"]) expect(body).not.toContain(word);
  const markupCard = card(page, MARKUP);
  await expect(markupCard.locator("b, a")).toHaveCount(0);
  const markupTitle = await markupCard.locator("h4").innerText();
  const markupSummary = await markupCard.locator("p").first().innerText();
  steps.push({ step: "1 first look", sections, groups, markupTitle, markupSummary, cards: await page.locator("article h4").allTextContents() });
  await page.screenshot({ path: `e2e/screens/p5a-improve-${project}.png`, fullPage: true });

  // The bucket list: edit, Save, and the file holds it.
  const box = page.getByRole("textbox", { name: "Bucket list" });
  await expect(box).toHaveValue("- [ ] Make the home page faster\n");
  await box.fill("- [ ] Make the home page faster\n- [ ] Write a short guide for new people\n");
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.getByText(/^Saved\. \d+ new items? added/)).toBeVisible();
  const afterSave = await serverState(request);
  steps.push({ step: "2 bucket list saved", file: afterSave.bucket, notice: "Saved." });
  await page.reload();
  await expect(page.getByRole("textbox", { name: "Bucket list" })).toHaveValue(afterSave.bucket);

  // Start an idea.
  await card(page, SCRIPT).getByRole("button", { name: /^Start/ }).click();
  await expect(card(page, SCRIPT).getByText(/^Started\./)).toBeVisible();
  await expect(card(page, SCRIPT).getByRole("link", { name: "See the task" })).toBeVisible();
  steps.push({ step: "3 start an idea", state: stateOf(await serverState(request), SCRIPT) });

  // The second yes for an idea that is not measured yet.
  const prompt = card(page, PROMPT);
  await expect(prompt.getByText("Not measured yet")).toBeVisible();
  await prompt.getByRole("button", { name: /^Start/ }).click();
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toContainText("This change isn't measured yet (Phase 3 evals). Start anyway?");
  await page.screenshot({ path: `e2e/screens/p5a-confirm-${project}.png` });
  await checkPage(page, "confirm dialog");
  // P5a final: a toast shown while the dialog is open sits above its scrim
  // (hit-testing with pointer events on: the modal turns them off under it).
  const toastOnTop = await page.evaluate(() => {
    const toast = document.querySelector<HTMLElement>("[data-sonner-toast]");
    if (!toast) return null;
    const probe = document.createElement("style");
    probe.textContent = "* { pointer-events: auto !important; }";
    document.head.append(probe);
    const r = toast.getBoundingClientRect();
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    probe.remove();
    return top !== null && toast.contains(top);
  });
  expect(toastOnTop, "the Started toast is under the dialog's scrim").not.toBe(false);
  await dialog.getByRole("button", { name: "Not now" }).click();
  await expect(dialog).toHaveCount(0);
  const refused = stateOf(await serverState(request), PROMPT);
  await prompt.getByRole("button", { name: /^Start/ }).click();
  await page.getByRole("button", { name: "Start anyway" }).click();
  await expect(prompt.getByText(/^Started\./)).toBeVisible();
  steps.push({ step: "4 prompt idea needs a second yes", afterNotNow: refused, afterYes: stateOf(await serverState(request), PROMPT) });

  // Dismiss: Undo brings it back; letting the 5 seconds pass dismisses it for good.
  await card(page, DOC).getByRole("button", { name: /^Dismiss/ }).click();
  await expect(card(page, DOC)).toHaveCount(0);
  await page.getByRole("button", { name: "Undo" }).click();
  await expect(card(page, DOC)).toBeVisible();
  await page.waitForTimeout(5500);
  const undone = stateOf(await serverState(request), DOC);
  await card(page, CACHE).getByRole("button", { name: /^Dismiss/ }).click();
  await expect(card(page, CACHE)).toHaveCount(0);
  await expect.poll(async () => stateOf(await serverState(request), CACHE), { timeout: 15_000 }).toBe("dismissed");
  await page.reload();
  await expect(card(page, SCRIPT)).toBeVisible();
  await expect(card(page, CACHE)).toHaveCount(0);
  steps.push({ step: "5 dismiss", undone, dismissed: stateOf(await serverState(request), CACHE) });

  // Paste ideas.
  await page.getByRole("textbox", { name: "Paste a list of ideas" }).fill("- Try a faster test runner\n- Add a retry button to failed checks\n");
  await page.getByRole("button", { name: "Add ideas" }).click();
  await expect(page.getByText("Added 2 ideas.")).toBeVisible();
  await expect(card(page, "Try a faster test runner")).toBeVisible();
  steps.push({ step: "6 paste ideas", notice: "Added 2 ideas.", pasted: ["Try a faster test runner", "Add a retry button to failed checks"] });

  // This week.
  const week = page.getByRole("region", { name: "This week" });
  await expect(week).toContainText("Spent $1.25 of $5.00");
  await expect(week).toContainText("only accessibility problems");
  steps.push({ step: "7 this week", text: (await week.innerText()).replace(/ran \d+[smhd] ago/, "ran <time> ago") });

  // Phone: 44px controls. Both: light and dark, no sideways scroll, axe.
  if (project === "phone") {
    const small = await page.evaluate(() => {
      const bad: string[] = [];
      for (const el of document.querySelectorAll<HTMLElement>("main button, main textarea, main summary, main a")) {
        if (el.getClientRects().length === 0) continue;
        const r = el.getBoundingClientRect();
        if (r.height < 44 && el.tagName !== "A") bad.push(`${el.tagName}:${(el.getAttribute("aria-label") ?? el.textContent ?? "").slice(0, 30)} ${Math.round(r.height)}`);
      }
      return bad;
    });
    expect(small, "controls under 44px").toEqual([]);
  }
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.reload();
    await expect(card(page, SCRIPT)).toBeVisible();
    await checkPage(page, `improve ${scheme}`);
    await page.screenshot({ path: `e2e/screens/p5a-improve-${scheme}-${project}.png`, fullPage: true });
  }
  // P5a final: Scout (Improve only) is never a plan persona choice or default.
  await page.goto("/app/tasks/new?mode=plan");
  const planPick = page.getByLabel("Persona");
  await expect(planPick.locator("option", { hasText: "Planner" })).toHaveCount(1);
  await expect(planPick.locator("option", { hasText: "Scout" })).toHaveCount(0);
  await page.goto("/app/tasks/new?mode=deliver");
  const deliverPlan = page.getByLabel("Plan persona");
  await expect(deliverPlan.locator("option", { hasText: "Planner" })).toHaveCount(1);
  await expect(deliverPlan.locator("option", { hasText: "Scout" })).toHaveCount(0);
  // /improve leads to the same page.
  await page.goto("/app/improve");
  await expect(page).toHaveURL(/\/app\/settings\/improve$/);

  const done = await control<{ match: boolean; rendered: string }>(request, "/_test/finish_improve", { project, steps });
  expect(done.match, done.rendered).toBe(true);
});

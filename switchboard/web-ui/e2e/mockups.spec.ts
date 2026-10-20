import { existsSync } from "node:fs";
import AxeBuilder from "@axe-core/playwright";
import { type APIRequestContext, chromium, expect, type Locator, type Page, test } from "@playwright/test";

// mockups Task 6: design mockups on the question card, the plan gate card and
// the plan page, at phone and desktop width, against the M4 browser world
// (tests/e2e/mockups_server.py).
//
// Ways it can fail, written first:
// 1. an option's mockup is not under its option, or the question's is not
//    under the legend; a thumbnail picks the option when clicked;
// 2. an HTML mockup is framed without an empty `sandbox` attribute, so its
//    script runs: it retitles the dashboard or reaches a server route;
// 3. a direct navigation to /api/mockups/{id} runs the same script;
// 4. a thumbnail does not enlarge on click or Enter, or Escape and Close do
//    not shut the dialog;
// 5. the plan gate card or the plan page does not show the plan's mockups;
// 6. the thumbnails scroll the phone sideways, or axe finds a serious
//    problem on the card in light or dark.

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

interface World {
  question: string;
  gate: string;
  task: string;
  html: string;
}

async function control<T>(request: APIRequestContext, path: string, data: unknown = {}): Promise<T> {
  const response = await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()}`).toBeTruthy();
  return response.json() as Promise<T>;
}

async function beaconHits(request: APIRequestContext): Promise<number> {
  const response = await request.get("/_test/beacon_count");
  expect(response.ok()).toBeTruthy();
  return ((await response.json()) as { hits: number }).hits;
}

/** No sideways scroll, and no serious or critical axe violation in `scope`. */
async function checkPage(page: Page, name: string, scope: string) {
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(sideways, `${name}: page scrolls sideways`).toBe(false);
  // Legacy mode: axe's default opens a page to merge the frames' results,
  // which hangs a one-process Chromium (an agent's macOS sandbox). The
  // mockup frames are opaque sandboxed documents axe could not enter anyway.
  const { violations } = await new AxeBuilder({ page }).include(scope).setLegacyMode().analyze();
  const bad = violations.filter((v) => v.impact === "serious" || v.impact === "critical");
  expect(
    bad.map((v) => `${v.id}: ${v.nodes.map((n) => n.target.join(" ")).join(" | ")}`),
    `${name}: axe`,
  ).toEqual([]);
}

/** Each thumbnail in `scope`: [name, "img" | "iframe", sandbox attribute]. */
async function thumbs(scope: Locator): Promise<[string, string, string | null][]> {
  return scope.locator(".mockup").evaluateAll((items) =>
    items.map((li): [string, string, string | null] => {
      const frame = li.querySelector("iframe");
      return [
        li.querySelector(".mockup-name")?.textContent ?? "",
        frame ? "iframe" : li.querySelector("img") ? "img" : "none",
        frame ? frame.getAttribute("sandbox") : null,
      ];
    }),
  );
}

async function loaded(scope: Locator) {
  const imgs = scope.locator("img.mockup-img");
  for (let i = 0; i < (await imgs.count()); i++) {
    await expect.poll(() => imgs.nth(i).evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0)).toBe(true);
  }
}

test("Mockups: thumbnails per option, sandboxed HTML, the dialog, the plan", async ({ page, request }, info) => {
  const project = info.project.name;
  const steps: Record<string, unknown>[] = [];
  const world = await control<World>(request, "/_test/mockups_world");
  const hitsBefore = await beaconHits(request);

  // 1. The decision card: the question's mockup under the legend, each
  //    option's under its option.
  await page.goto(`/app/questions/${world.question}`);
  const card = page.locator(`article[data-question-id="${world.question}"]`);
  await expect(card.locator("fieldset")).toBeVisible();
  const titleBefore = await page.title();
  const fieldset = card.locator("fieldset").first();
  const underLegend = fieldset.locator(":scope > .mockups");
  const rows = fieldset.locator(".option-row");
  await expect(rows).toHaveCount(2);
  await loaded(card);
  const frame = rows.nth(1).locator("iframe.mockup-frame");
  await expect(frame).toHaveAttribute("sandbox", "");
  await expect(frame).toHaveAttribute("referrerpolicy", "no-referrer");
  // Let the framed HTML load and its script try: nothing may change.
  await expect.poll(async () => (await frame.elementHandle())?.contentFrame().then((f) => f?.url() ?? "")).toContain(
    `/api/mockups/${world.html}`,
  );
  await page.waitForTimeout(800);
  const titleAfter = await page.title();
  const hitsAfter = await beaconHits(request);
  expect(titleAfter).toBe(titleBefore);
  expect(titleAfter).not.toBe("pwned");
  expect(hitsAfter - hitsBefore).toBe(0);
  const picked = await rows.nth(0).locator("input").isChecked();
  steps.push({
    step: "1 the decision card: under the legend and under each option",
    under_legend: await thumbs(underLegend),
    option_cards: await thumbs(rows.nth(0)),
    option_list: await thumbs(rows.nth(1)),
    title_unchanged: titleAfter === titleBefore,
    beacon_hits: hitsAfter - hitsBefore,
  });
  await page.screenshot({ path: `e2e/screens/mockups-question-${project}.png`, fullPage: true });

  // 2. Click enlarges; Escape closes. Enter enlarges; Close closes. Neither
  //    picks the option.
  const cardsButton = rows.nth(0).getByRole("button", { name: "Enlarge mockup option-a.svg" });
  await cardsButton.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("heading", { name: "option-a.svg" })).toBeVisible();
  await expect(dialog.locator("img.mockup-img.large")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(cardsButton).toBeFocused(); // focus comes back to the thumbnail
  const listButton = rows.nth(1).getByRole("button", { name: "Enlarge mockup option-b.html" });
  await listButton.focus();
  await page.keyboard.press("Enter");
  await expect(dialog).toBeVisible();
  const large = dialog.locator("iframe.mockup-frame.large");
  await expect(large).toHaveAttribute("sandbox", "");
  await page.waitForTimeout(500);
  await page.screenshot({ path: `e2e/screens/mockups-dialog-${project}.png` });
  await dialog.getByRole("button", { name: "Close" }).click();
  await expect(dialog).toHaveCount(0);
  await expect(listButton).toBeFocused(); // focus comes back to the thumbnail
  const stillUnpicked = !(await rows.nth(0).locator("input").isChecked()) && !(await rows.nth(1).locator("input").isChecked());
  expect(picked).toBe(false);
  expect(stillUnpicked).toBe(true);
  steps.push({
    step: "2 click and Enter enlarge, Escape and Close shut it",
    enlarged_html_sandbox: "",
    options_picked: !stillUnpicked,
    focus_back: true,
  });
  for (const scheme of ["light", "dark"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await checkPage(page, `question ${scheme}`, `article[data-question-id="${world.question}"]`);
  }

  // 3. A direct navigation to the HTML mockup: the CSP sandbox holds.
  const direct = await page.goto(`/api/mockups/${world.html}`);
  expect(direct?.status()).toBe(200);
  expect(direct?.headers()["content-security-policy"]).toContain("sandbox");
  await page.waitForTimeout(800);
  const hitsDirect = await beaconHits(request);
  expect(hitsDirect - hitsBefore).toBe(0);
  steps.push({
    step: "3 a direct navigation runs no script",
    content_type: direct?.headers()["content-type"],
    beacon_hits: hitsDirect - hitsBefore,
  });

  // 4. The plan gate card and the plan page show the plan's mockups.
  await page.emulateMedia({ colorScheme: "light" });
  await page.goto(`/app/questions/${world.gate}`);
  const gate = page.locator(`article[data-question-id="${world.gate}"]`);
  await expect(gate.locator(".mockup")).toHaveCount(2);
  await loaded(gate);
  const gateThumbs = await thumbs(gate);
  await page.goto(`/app/tasks/${world.task}/plan`);
  const plan = page.locator(".plan-page");
  await expect(plan.locator(".mockup")).toHaveCount(2);
  await loaded(plan);
  const planThumbs = await thumbs(plan);
  await page.screenshot({ path: `e2e/screens/mockups-plan-${project}.png`, fullPage: true });
  await checkPage(page, "plan page", ".plan-page");
  steps.push({
    step: "4 the plan gate card and the plan page",
    gate: gateThumbs,
    plan_page: planThumbs,
  });

  const done = await control<{ match: boolean; rendered: string }>(request, "/_test/finish_mockups", { project, steps });
  expect(done.match, done.rendered).toBe(true);
});

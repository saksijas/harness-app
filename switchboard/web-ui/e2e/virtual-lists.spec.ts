import { expect, test, type Page } from "@playwright/test";
import { needChromium } from "./look";

// 083 F1 fix: the Tasks list with 400 rows, in a real browser (real row
// heights, real scrolling). Ways it can fail, written first:
// 1. every row is in the DOM (the list is not virtual);
// 2. the list starts at the wrong place (its offset from the top of the page
//    was read before the heading and filters were laid out), so scrolling to
//    the bottom shows a gap or the wrong rows;
// 3. the last row cannot be reached, or rows past the first screen are blank;
// 4. folding the section above (phone: Moving) leaves the list misplaced.

needChromium();

const ROWS = 400;
const FIRST = 150; // the "Needs you" rows when two sections are listed
const task = (i: number) => ({
  id: `t_${i}`, title: `Task number ${i}`, short_title: `Task number ${i}`, repo: "app", status: "active",
  mode: "deliver", queue_pos: null, created_at: "2026-11-01T10:00:00Z", updated_at: "2026-11-01T10:00:00Z",
  stage: { kind: "delivery", current: "build", states: { plan: "done", build: "current", check: "waiting", review: "waiting", pr: "waiting" }, round: 1, round_cap: 3, reason: "building" },
  next_action: { kind: "open_run", label: "Open run", href: `/runs/r_${i}` },
});

async function answerApi(page: Page, split = false) {
  const rows = Array.from({ length: ROWS }, (_, i) => ({
    task: task(i), section: split && i >= FIRST ? "done" : "needs_you", pinned: false, snoozed_until: null, pr: null, unread: false,
  }));
  await page.route("**/api/**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/events") return route.abort();
    const body =
      path === "/api/task-list" ? { rows, done_count: 0 }
      : path === "/api/overview" ? { queue: [], drafts: [], runs: [], pending_questions: 0, last_event_id: 1, needs_you: 0 }
      : path === "/api/inbox/items" ? { items: [], needs_you: 0 }
      : {};
    return route.fulfill({ json: body });
  });
}

test("Tasks with 400 rows: few nodes, and the last row is reachable and shown", async ({ page }) => {
  await answerApi(page);
  await page.goto("/app/tasks");
  const rows = page.locator("[data-task]");
  await expect(rows.first()).toBeVisible();
  // 1. only the rows near the screen are in the DOM
  expect(await rows.count()).toBeLessThanOrEqual(60);
  await expect(page.getByText("Task number 0", { exact: true })).toBeVisible();

  // 2 and 3. scroll to the bottom: the last row shows, in the viewport, with text
  // (row heights are measured as rows appear, so the page may grow while
  // scrolling: keep going to the bottom until it stops moving)
  await expect
    .poll(async () => {
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
      return page.evaluate(() => Math.round(document.documentElement.scrollHeight - window.scrollY - window.innerHeight));
    })
    .toBeLessThanOrEqual(1);
  const last = page.getByText(`Task number ${ROWS - 1}`, { exact: true });
  await expect(last).toBeVisible();
  await expect
    .poll(async () => {
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
      return last.evaluate((el) => {
        const r = el.getBoundingClientRect();
        return r.top >= 0 && r.bottom <= window.innerHeight;
      });
    })
    .toBe(true);
  expect(await rows.count()).toBeLessThanOrEqual(60);
  // no gap: the rows on screen run down to the end of the page
  const gap = await page.evaluate(() => {
    const items = [...document.querySelectorAll("[data-task]")];
    const bottom = Math.max(...items.map((el) => el.getBoundingClientRect().bottom));
    return document.documentElement.getBoundingClientRect().bottom - bottom;
  });
  expect(gap).toBeLessThan(200);

  // scroll back up through the middle: rows there are real rows, not blanks
  await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight / 2));
  await expect.poll(async () => (await rows.allInnerTexts()).filter((t) => /Task number \d+/.test(t)).length).toBeGreaterThan(5);
  const texts = await rows.allInnerTexts();
  expect(texts.every((t) => /Task number \d+/.test(t))).toBe(true);
});

// The second section's list starts thousands of px down the page: its offset
// must be measured, not guessed, or its rows land in the wrong place.
test("a second long section below a first one: its last row is reachable", async ({ page }) => {
  await answerApi(page, true);
  await page.goto("/app/tasks");
  await expect(page.locator("[data-task]").first()).toBeVisible();
  const last = page.getByText(`Task number ${ROWS - 1}`, { exact: true });
  await expect
    .poll(async () => {
      await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
      return last.evaluate((el) => {
        const r = el.getBoundingClientRect();
        return r.top >= 0 && r.bottom <= window.innerHeight;
      }).catch(() => false);
    })
    .toBe(true);
  // halfway through the second list: rows from it, none blank
  await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight - 12000));
  await expect
    .poll(async () => {
      const t = await page.locator("ul.task-list").nth(1).locator("[data-task]").allInnerTexts();
      return t.length > 5 && t.every((x) => /Task number (1[5-9]\d|[23]\d\d)/.test(x));
    })
    .toBe(true);
  // and they are the ones on screen (a wrong offset renders rows far off screen)
  await expect
    .poll(() =>
      page.evaluate(
        () => [...document.querySelectorAll("[data-task]")].filter((e) => {
          const r = e.getBoundingClientRect();
          return r.bottom > 0 && r.top < innerHeight;
        }).length,
      ),
    )
    .toBeGreaterThanOrEqual(3);
  expect(await page.locator("[data-task]").count()).toBeLessThanOrEqual(120);
});

import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// Pair Task 25: the navigation. A rail of eight places (workspace Task 5) on a desktop; a bar of
// Home, Feed, Chat and More on a phone (More holds Tasks, Workspace, Issues, Worktrees
// and Settings). Each project acts on its own two tasks
// (tests/e2e/look_server.py, /_test/nav_world).
//
// Ways it can fail, written first:
// 1. a place unreachable on a phone;
// 2. two places current at once;
// 3. the Feed badge stale after a thread is opened;
// 4. the bar covering page content, a tap target under 44 px, or axe failing.

needChromium();

type Ids = Record<"running" | "runningTitle" | "unread" | "unreadTitle", string>;

const PLACES = [
  { label: "Home", path: "/app/", h1: "Home" },
  { label: "Feed", path: "/app/feed", h1: "Feed" },
  { label: "Tasks", path: "/app/tasks", h1: "Tasks" },
  { label: "Workspace", path: "/app/workspace", h1: "Workspace" }, // workspace Task 5
  { label: "Issues", path: "/app/issues", h1: "Issues" },
  { label: "Worktrees", path: "/app/worktrees", h1: "Worktrees" },
  { label: "Chat", path: "/app/chat", h1: "Orchestrator" },
  { label: "Settings", path: "/app/settings", h1: /^(Settings|General)$/ },
] as const;
const PHONE_BAR = ["Home", "Feed", "Chat", "More"];
const BEHIND_MORE = ["Tasks", "Workspace", "Issues", "Worktrees", "Settings"]; // workspace Task 5: Workspace

const main = (page: Page) => page.getByRole("navigation", { name: "Main" });

/** The labels of every current item in the main navigation and the More sheet. */
async function current(page: Page): Promise<string[]> {
  return page.evaluate(() =>
    Array.from(document.querySelectorAll('nav[aria-label="Main"] [aria-current="page"], .more-list [aria-current="page"]')).map(
      (n) => n.textContent?.replace(/\d+$/, "").trim() ?? "",
    ),
  );
}

test("every place opens its page, is current alone, and the bar never covers content", async ({ page, request }, info) => {
  const phone = info.project.name === "phone";
  const ids = (await seed<Record<string, Ids>>(request, "/_test/nav_world"))[info.project.name]!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/");
    await expect(page.getByRole("heading", { level: 1, name: "Home" })).toBeVisible();
    const items = main(page).locator("a, button");
    if (phone) {
      // 1. the bar holds four items, More among them
      await expect(items).toHaveText(PHONE_BAR.map((l) => new RegExp(`^${l}`)));
      await expect(main(page).getByRole("button", { name: /^More/ })).toHaveAttribute("aria-haspopup", "dialog");
      // 4. every tap target is at least 44 px
      for (const box of await items.evaluateAll((els) => els.map((e) => e.getBoundingClientRect().height)))
        expect(box).toBeGreaterThanOrEqual(44);
    } else {
      await expect(items).toHaveText(PLACES.map((p) => new RegExp(`^${p.label}`)));
    }
    // the badges: Feed's unread count is up, Tasks (or More) pulses while a run is live
    await expect(main(page).getByLabel(/\d+ unread/)).toBeVisible();
    await expect(main(page).getByLabel("Tasks moving")).toBeVisible();
    await checkPage(page, `nav-${scheme}`);
    await shoot(page, "t25-nav", scheme, info.project.name);
  }

  // every place: its page's h1 names it, and only it is current (2)
  for (const place of PLACES) {
    if (phone && BEHIND_MORE.includes(place.label)) {
      await page.goto("/app/");
      await main(page).getByRole("button", { name: /^More/ }).click();
      const sheet = page.getByRole("dialog", { name: "More" });
      await expect(sheet).toBeVisible();
      if (place.label === "Tasks") {
        await checkPage(page, "more-sheet");
        await shoot(page, "t25-more", "light", "phone");
        for (const h of await sheet.getByRole("link").evaluateAll((els) => els.map((e) => e.getBoundingClientRect().height)))
          expect(h).toBeGreaterThanOrEqual(44);
      }
      await sheet.getByRole("link", { name: place.label, exact: true }).click(); // a link closes the sheet
      await expect(sheet).toHaveCount(0);
    } else {
      await main(page).getByRole("link", { name: new RegExp(`^${place.label}`) }).click();
    }
    await expect(page.getByRole("heading", { level: 1, name: place.h1 })).toBeVisible();
    expect(new URL(page.url()).pathname.replace(/\/$/, "")).toMatch(new RegExp(`^${place.path.replace(/\/$/, "")}`));
    if (phone) {
      // More is current on the pages it holds, and the bar's own items are not
      const behindMore = BEHIND_MORE.includes(place.label);
      const labels = await current(page);
      expect(labels, place.label).toHaveLength(1);
      expect(labels[0]).toMatch(new RegExp(behindMore ? "^More" : `^${place.label}`));
    } else {
      expect((await current(page)).map((l) => l.replace(/\d+ ?(unread|need you)?$/, "").trim()), place.label).toEqual([place.label]);
    }
  }

  // 4. at the bottom of a page the bar leaves the last block clear
  if (phone) {
    await page.goto("/app/feed");
    await expect(page.getByRole("heading", { level: 1, name: "Feed" })).toBeVisible();
    await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
    const gap = await page.evaluate(() => {
      const last = document.querySelector("main")!.lastElementChild!.getBoundingClientRect();
      return document.querySelector("footer.tabbar")!.getBoundingClientRect().top - last.bottom;
    });
    expect(gap).toBeGreaterThanOrEqual(0);
  }

  // 3. opening an unread thread takes it off the badge
  await page.goto("/app/feed");
  const badge = main(page).getByLabel(/\d+ unread/);
  await expect(badge).toBeVisible();
  const before = Number(((await badge.getAttribute("aria-label")) ?? "").split(" ")[0]);
  await page.getByRole("button", { name: ids.unreadTitle }).click();
  if (before > 1) await expect(main(page).getByLabel(`${before - 1} unread`)).toBeVisible();
  else await expect(main(page).getByLabel(/\d+ unread/)).toHaveCount(0);
});

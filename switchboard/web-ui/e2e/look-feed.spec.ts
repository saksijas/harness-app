import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// Pair Task 21: the Feed, one stream threaded by task. Each project acts on
// its own two tasks (tests/e2e/look_server.py, /_test/feed_world).
//
// Ways it can fail, written first:
// 1. a running thread not at the top (not in "Running");
// 2. an opened thread still unread on Home (its card) or in the badge;
// 3. agent text rendered as HTML or Markdown;
// 4. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

type Ids = Record<"running" | "runningTitle" | "unread" | "unreadTitle", string>;

test("the feed: pinned running threads; opening a thread acknowledges it", async ({ page, request }, info) => {
  const ids = (await seed<Record<string, Ids>>(request, "/_test/feed_world"))[info.project.name]!;
  const unreadBefore = (await (await request.get("/api/feed/unread")).json()).unread as number;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/?view=activity");
    await expect(page.getByRole("heading", { level: 1, name: "Feed" })).toBeVisible();
    // 1. the running thread is pinned above the stream
    const running = page.getByRole("region", { name: "Running" });
    await expect(running.getByText(ids.runningTitle)).toBeVisible();
    await expect(page.getByRole("region", { name: "Latest" }).getByText(ids.runningTitle)).toHaveCount(0);
    // the unread thread wears its dot
    const head = page.getByRole("button", { name: new RegExp(ids.unreadTitle) });
    await expect(head.getByRole("img", { name: "Unread" })).toBeVisible();
    await checkPage(page, `feed-${scheme}`);
    await shoot(page, "t21-feed", scheme, info.project.name);
  }

  // 2. opening the thread acknowledges it through the gate
  const head = page.getByRole("button", { name: new RegExp(ids.unreadTitle) });
  await head.click();
  await expect(head).toHaveAttribute("aria-expanded", "true");
  const body = page.locator(`li[data-task="${ids.unread}"]`);
  await expect(body.locator(".feed-entry-text")).toHaveText(["Builder finished its turn"]);
  // 3. the agent's text as text: two clean lines, no markup
  await expect(body.locator("p.feed-entry-preview")).toHaveText("one\n**two**", { useInnerText: true });
  await expect(body.locator("img, strong, script")).toHaveCount(0);
  await expect(head.getByRole("img", { name: "Unread" })).toHaveCount(0);
  await expect
    .poll(async () => (await (await request.get(`/api/tasks/${ids.unread}/card`)).json()).unread)
    .toBe(false);
  await expect
    .poll(async () => (await (await request.get("/api/feed/unread")).json()).unread)
    .toBe(unreadBefore - 1);
  await checkPage(page, "feed-opened");
  await shoot(page, "t21-feed-opened", "light", info.project.name);

  // Home: the task's card has no unread dot
  await page.goto(`/app/tasks/${ids.unread}`);
  const card = page.getByRole("article", { name: new RegExp(ids.unreadTitle) });
  await expect(card).toBeVisible();
  await expect(card.getByRole("img", { name: "Unread" })).toHaveCount(0);
  await page.goto("/app/");
  await expect(page.getByRole("heading", { level: 1, name: "Home" })).toBeVisible();
});

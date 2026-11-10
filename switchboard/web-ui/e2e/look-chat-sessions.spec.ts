import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// 051 Task 4 (spec 2026-11-03-051 §8, §11): Chat with its sessions on the
// side. The world is tests/e2e/look_server.py /_test/chat_sessions_world: two
// past sessions per project (yesterday and three days ago); "Before sessions"
// stays current, so the other Look specs keep their chat. Nothing here makes
// a session current or starts one (the daemon is shared).
//
// Ways it can fail, written first:
// 1. the sidebar is missing, a session is in the wrong day group, or the dot
//    is not on the current session (the one Telegram talks to);
// 2. a past session does not open at /chat/<id>, or shows another thread;
// 3. its header lacks the title, Make current or the message count;
// 4. agent text in a past thread is rendered as markup;
// 5. sideways scroll or an axe failure, light or dark; on a phone, no
//    Sessions drawer.

needChromium();

type Ids = Record<"past" | "pastTitle" | "older" | "olderTitle", string>;

async function ids(request: Parameters<typeof seed>[0], who: string): Promise<Ids> {
  return (await seed<Record<string, Ids>>(request, "/_test/chat_sessions_world"))[who]!;
}

async function openSide(page: Page, phone: boolean) {
  if (phone) await page.getByRole("button", { name: "Sessions", exact: true }).click();
  return page.getByRole("navigation", { name: "Chat sessions" });
}

test("past sessions on the side, a past session open", async ({ page, request }, info) => {
  const who = info.project.name;
  const phone = who === "phone";
  const s = await ids(request, who);
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/chat");
    // the current session's header
    await expect(page.getByRole("heading", { level: 2, name: "Before sessions" })).toBeVisible();
    await expect(page.locator(".session-head")).toContainText("current");

    // 1. the sidebar: day groups, the dot on the current session, search
    const side = await openSide(page, phone);
    await expect(side.getByRole("button", { name: "New session" })).toBeVisible();
    const yesterday = side.getByRole("region", { name: "Yesterday" });
    await expect(yesterday.getByRole("link", { name: new RegExp(s.pastTitle) })).toBeVisible();
    const week = side.getByRole("region", { name: "This week" });
    await expect(week.getByRole("link", { name: new RegExp(s.olderTitle) })).toBeVisible();
    const today = side.getByRole("region", { name: "Today" });
    const legacy = today.getByRole("link", { name: /Before sessions/ });
    await expect(legacy.getByRole("img", { name: /current/ })).toBeVisible();
    await expect(yesterday.getByRole("img", { name: /current/ })).toHaveCount(0);
    await side.getByRole("searchbox", { name: "Search sessions" }).fill(`queue cleanup ${who}`);
    await expect(side.getByRole("link", { name: new RegExp(s.pastTitle) })).toBeHidden();
    await expect(side.getByRole("link", { name: new RegExp(s.olderTitle) })).toBeVisible();
    await side.getByRole("searchbox", { name: "Search sessions" }).fill("");
    if (phone) {
      await expect(side).toBeInViewport({ ratio: 1 }); // the sheet has settled
      await page.waitForTimeout(400); // its slide-in ends
      await shoot(page, "chat-sessions-drawer", scheme, who);
    }

    // 2. a past session at /chat/<id>, its own thread
    await side.getByRole("link", { name: new RegExp(s.pastTitle) }).click();
    await expect(page).toHaveURL(new RegExp(`/chat/${s.past}$`));
    await expect(page.getByRole("heading", { level: 2, name: s.pastTitle })).toBeVisible();
    // 3. Make current and the count
    const head = page.locator(".session-head");
    await expect(head.getByRole("button", { name: "Make current" })).toBeVisible();
    await expect(head).toContainText("2 messages");
    // 4. hostile text stays text
    await expect(page.locator(".chat-scroll").getByText("<script>alert(1)</script>", { exact: false })).toBeVisible();
    await expect(page.locator("main script")).toHaveCount(0);
    await expect(page.locator(".chat-scroll").getByText(s.olderTitle)).toHaveCount(0);
    await checkPage(page, `chat session ${scheme} ${who}`);
    await shoot(page, "chat-sessions-open", scheme, who);
  }
});

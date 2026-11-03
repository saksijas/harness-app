import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// 048 Task 8 (spec 2026-11-03-048-050 §4, §8 Look): Chat and an agent's view
// in the terminal and the hybrid look, at phone and desktop width, light and
// dark. The look is CSS, so this asserts the attribute, the computed font and
// the markers' pseudo-content, not pixels. Worlds: /_test/chat_world and
// /_test/agents_world (tests/e2e/look_server.py).
//
// Ways it can fail, written first:
// 1. auto is not terminal on a desktop and hybrid on a phone;
// 2. a forced look (Settings) is not applied, or does not survive a reload;
// 3. terminal leaves the chat in a proportional font, or misses the ❯ / ●
//    markers; hybrid changes look B (a monospace thread, a ❯ marker);
// 4. the prompt glyph shows in hybrid, or not in terminal;
// 5. sideways scroll or an axe failure in either look.

needChromium();

const mono = (family: string) => /ui-monospace|SFMono|Menlo|Consolas|monospace/.test(family);

async function look(page: Page, choice: "auto" | "terminal" | "hybrid") {
  await page.addInitScript((c) => {
    if (c === "auto") localStorage.removeItem("sb.look");
    else localStorage.setItem("sb.look", c);
  }, choice);
}

// 051's Chat remounts the thread once the sessions load (its key goes from
// "current" to the session id), so the probe retries until both are there.
async function chatProbe(page: Page) {
  const read = () =>
    page.evaluate(() => {
      const thread = document.querySelector(".chat .messages");
      const mine = document.querySelector('.msg.first[data-role="you"] .msg-mark');
      if (!thread || !mine) return null;
      return {
        look: document.documentElement.getAttribute("data-look"),
        font: getComputedStyle(thread).fontFamily,
        size: getComputedStyle(thread).fontSize,
        mark: getComputedStyle(mine, "::before").content,
      };
    });
  let got: Awaited<ReturnType<typeof read>> = null;
  await expect.poll(async () => (got = await read())).not.toBeNull();
  return got!;
}

test("auto: terminal on a desktop, hybrid on a phone", async ({ page, request }, info) => {
  await seed(request, "/_test/chat_world");
  await look(page, "auto");
  await page.goto("/app/chat");
  await expect(page.locator(".chat .messages li.msg").first()).toBeVisible();
  const got = await chatProbe(page);
  expect(got.look).toBe(info.project.name === "desktop" ? "terminal" : "hybrid");
});

for (const choice of ["terminal", "hybrid"] as const) {
  test(`Chat and an agent in the ${choice} look`, async ({ page, request }, info) => {
    const who = info.project.name;
    await seed(request, "/_test/chat_world");
    const agents = (await seed<Record<string, Record<"run", string>>>(request, "/_test/agents_world"))[who]!;
    await look(page, choice);
    for (const scheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.goto("/app/chat");
      await expect(page.locator(".chat .messages li.msg").first()).toBeVisible();
      const got = await chatProbe(page);
      expect(got.look).toBe(choice);
      if (choice === "terminal") {
        expect(mono(got.font), got.font).toBe(true);
        expect(got.size).toBe(who === "desktop" ? "13px" : "14px");
        expect(got.mark).toBe('"❯"');
      } else {
        expect(got.mark).toBe("none");
      }
      await checkPage(page, `chat ${choice} ${scheme} ${who}`);
      await shoot(page, `terminal-chat-${choice}`, scheme, who);

      await page.goto(`/app/agents/${agents.run}`);
      const entry = page.locator('.ws-entry[data-role="agent"]').first();
      await expect(entry).toBeVisible();
      const marker = await entry.evaluate((e) => getComputedStyle(e, "::before").content);
      const prompt = await page.locator(".agent-ask .term-prompt").evaluate((e) => getComputedStyle(e).display);
      if (choice === "terminal") {
        expect(marker).toBe('"●"');
        expect(prompt).not.toBe("none");
      } else {
        expect(marker).toBe("none");
        expect(prompt).toBe("none");
      }
      await checkPage(page, `agent ${choice} ${scheme} ${who}`);
      await shoot(page, `terminal-agent-${choice}`, scheme, who);
    }
  });
}

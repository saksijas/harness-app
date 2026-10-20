import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// CLI Chat Task 2: delivery 1 of the CLI-style Chat
// (docs/superpowers/plans/2026-10-20-cli-chat-delivery-1.md). Nothing on
// screen changes yet: this checks that the world tests/e2e/look_server.py
// /_test/cli_chat_world reaches the Chat page, and that the CLI Chat size
// tokens (CLI Chat Task 1) compute to their sizes at each width. The name
// sorts after look-chat.spec.ts, so that spec reads the thread before these
// turns are added.
//
// Ways it can fail, written first:
// 1. the route seeds twice (a second call returns other ids or more turns),
//    or before chat_world (the marker turn older than the chatter);
// 2. the marker turn or the small table's header missing from the thread;
// 3. --gutter not 16px on a phone or not 24px from 1024px; --footer-h not
//    44px; --drawer-w not 320px; --line-gap and --turn-gap off the scale;
// 4. the long word, the wide table or the hostile text makes the page scroll
//    sideways, or breaks axe (checkPage), in either scheme.

needChromium();

type Crew = Record<"running" | "needs_you" | "idle", string>;
type CliWorld = {
  marker: string;
  turns: string[];
  tables: { small: string; wide: string };
  crew: Record<string, Crew>;
  decisions: Record<"plan" | "permission" | "text", string>;
  eta: { done: string[]; live: string };
};

test("CLI Chat: the test world reaches Chat, and the size tokens compute", async ({ page, request }, info) => {
  const who = info.project.name;
  const world = await seed<CliWorld>(request, "/_test/cli_chat_world");
  // 1. seeded once: the route itself (not the seed cache) returns the same ids
  const again = await request.post("/_test/cli_chat_world", { data: {} });
  expect(again.ok()).toBeTruthy();
  expect(await again.json()).toEqual(world);
  expect(Object.keys(world.crew).sort()).toEqual(["desktop", "phone"]);
  expect(world.eta.done).toHaveLength(3);
  const conversation = await request.get("/api/conversation?limit=200");
  const texts = ((await conversation.json()) as { messages: { id: string; text: string }[] }).messages;
  const at = texts.findIndex((m) => m.id === world.turns[0]);
  expect(texts[at]?.text.startsWith(world.marker)).toBe(true);
  expect(texts.findIndex((m) => m.text.includes("Two plans are waiting"))).toBeLessThan(at);

  const gutter = { phone: "16px", desktop: "24px" }[who as "phone" | "desktop"];
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/chat");
    await expect(page.getByRole("heading", { level: 1, name: "Orchestrator" })).toBeVisible();
    // 2. the marker turn and the small table's header (as text until delivery 3)
    const marker = page.locator("li.msg", { hasText: world.marker });
    await marker.scrollIntoViewIfNeeded();
    await expect(marker).toBeVisible();
    await expect(page.locator("li.msg", { hasText: /Phase\W*Tasks\W*Done/ })).toHaveCount(1);
    // 3. the tokens, read through a probe's computed sizes
    const sizes = await page.evaluate(() => {
      const probe = document.createElement("div");
      probe.style.cssText =
        "position:absolute;visibility:hidden;box-sizing:content-box;padding-left:var(--gutter);" +
        "height:var(--footer-h);width:var(--drawer-w);margin-top:var(--line-gap);margin-bottom:var(--turn-gap)";
      document.body.append(probe);
      const s = getComputedStyle(probe);
      const got = {
        gutter: s.paddingLeft,
        footer: s.height,
        drawer: s.width,
        lineGap: s.marginTop,
        turnGap: s.marginBottom,
      };
      probe.remove();
      return got;
    });
    expect(sizes).toEqual({ gutter, footer: "44px", drawer: "320px", lineGap: "4px", turnGap: "12px" });
    // 4. no sideways scroll, no serious axe violation
    await checkPage(page, `cli chat ${scheme} ${who}`);
    await shoot(page, "cli-chat-d1", scheme, who);
  }
});

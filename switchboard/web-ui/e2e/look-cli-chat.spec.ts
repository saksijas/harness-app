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

// CLI Chat Task 3: Chat edge to edge with one top bar, a CLI footer and a
// Crew drawer (spec §3.2, §3.4, §3.5; docs/superpowers/plans/2026-10-20-cli-
// chat-delivery-2.md). Same world.
//
// Ways the layout can fail, written first:
// 1. a second header ("Orchestrator" card) or the needs-you pill survives;
// 2. the thread does not reach the right edge, or a band sits under the
//    footer (1280 and 2560);
// 3. the last message is hidden behind the dock, the prompt or the footer;
// 4. the crew panel or the phone's crew row is still there;
// 5. the drawer does not open from the footer or with `c`, Escape leaves it
//    open, or focus is lost when it closes;
// 6. `c` typed in the composer opens the drawer;
// 7. `a`/`d` answer the docked decision while the drawer is open;
// 8. "need you" scrolls somewhere other than the oldest open decision;
// 9. the footer's counts disagree with /api/overview;
// 10. on a phone: a footer control under 44px, or the footer under the tab bar.

type Run = { status: string; pending_question_id?: string | null };
type Queued = { status: string; stage?: { reason?: string | null } | null };

/** What the footer should count, the way crewCounts reads useCrew's items
 * (lib/status statusOf / statusOfTask): working is working, starting or quiet;
 * queued is up next or waiting. */
function expectedCounts(overview: { runs: Run[]; queue: Queued[] }): { working: number; queued: number } {
  const runStatus = (r: Run) =>
    r.pending_question_id
      ? "needs_you"
      : ({ starting: "starting", running: "working", waiting: "needs_you", failed: "stuck", done: "done", stopped: "done" } as Record<string, string>)[
          r.status
        ] ?? "waiting";
  const UP_NEXT_OR_WAITING = new Set(["capacity", "queued", "waiting", "waiting_config"]);
  const KNOWN = new Set([
    ...UP_NEXT_OR_WAITING,
    "plan_gate", "question", "cap", "budget", "stalled", "error", "checks_failing", "planning", "building",
    "fixing_checks", "fixing_review", "checking", "reviewing", "publishing", "running", "draft", "watching",
    "pr_open", "idle", "reviewed", "merged", "done", "manual", "cancelled", "closed",
  ]);
  const taskQueued = (t: Queued) => {
    const reason = t.stage?.reason;
    return reason && KNOWN.has(reason) ? UP_NEXT_OR_WAITING.has(reason) : true; // a queued task is "Up next"
  };
  const runs = overview.runs.map(runStatus);
  return {
    working: runs.filter((s) => s === "working" || s === "starting").length,
    queued: runs.filter((s) => s === "waiting").length + overview.queue.filter((t) => t.status === "queued" && taskQueued(t)).length,
  };
}

test("Chat layout: one top bar, CLI footer, Crew drawer", async ({ page, request }, info) => {
  const who = info.project.name;
  await seed(request, "/_test/cli_chat_world");
  const answers: string[] = [];
  page.on("request", (r) => {
    if (r.method() === "POST" && /\/answer|\/allow|\/deny/.test(r.url())) answers.push(r.url());
  });
  const sizes = who === "desktop" ? [{ width: 1280, height: 800 }, { width: 2560, height: 1200 }] : [null];
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    for (const size of sizes) {
      if (size) await page.setViewportSize(size);
      const at = `${scheme} ${who}${size ? ` ${size.width}` : ""}`;
      await page.goto("/app/chat");
      const footer = page.getByRole("group", { name: "Status" });
      await expect(footer).toBeVisible();
      await expect(page.locator("ol.messages > li").first()).toBeVisible();

      // 1. one top bar: the tabs and the search, no header card, no pill
      await expect(page.locator(".chat-head, .need-pill")).toHaveCount(0);
      await expect(page.getByRole("tablist", { name: "Chat views" })).toHaveCount(1);
      await expect(page.getByRole("button", { name: "Search chat" })).toHaveCount(1);
      await expect(page.locator(".chat-topbar").getByRole("tablist", { name: "Chat views" })).toBeVisible();
      await expect(page.locator(".chat-topbar").getByRole("button", { name: "Search chat" })).toBeVisible();
      await expect(page.getByRole("heading", { level: 1, name: "Orchestrator" })).toBeAttached();

      // 2. edge to edge, the footer at the bottom, no document scroll
      if (size) {
        const box = await page.evaluate(() => ({
          right: innerWidth - document.querySelector(".chat-scroll")!.getBoundingClientRect().right,
          bottom: innerHeight - document.querySelector(".chat-footer")!.getBoundingClientRect().bottom,
          scroll: document.documentElement.scrollHeight - innerHeight,
        }));
        expect(box.right, `${at}: thread to the right edge`).toBeLessThanOrEqual(1);
        expect(box.bottom, `${at}: no band under the footer`).toBeLessThanOrEqual(1);
        expect(box.scroll, `${at}: the document does not scroll`).toBeLessThanOrEqual(0);
      }

      // 3. opens at the latest: the last row sits above the dock and the prompt
      const last = page.locator("ol.messages > li").last();
      await expect
        .poll(
          () =>
            page.evaluate(() => {
              const rows = document.querySelectorAll("ol.messages > li");
              const bottom = rows[rows.length - 1]!.getBoundingClientRect().bottom;
              const tops = [".decision-dock", "form.composer"]
                .map((s) => document.querySelector(s)?.getBoundingClientRect().top)
                .filter((t): t is number => t !== undefined);
              return bottom <= Math.min(...tops) + 0.5;
            }),
          { message: `${at}: the last message clears the dock and the prompt` },
        )
        .toBe(true);
      await expect(last).toBeInViewport();

      // 4. no crew panel, no crew row
      await expect(page.getByRole("complementary", { name: "Crew" })).toHaveCount(0);
      await expect(page.getByRole("navigation", { name: "Crew" })).toHaveCount(0);

      // 9. the counts agree with /api/overview
      await expect
        .poll(async () => {
          const overview = (await (await request.get("/api/overview")).json()) as { runs: Run[]; queue: Queued[] };
          const want = expectedCounts(overview);
          const names = await footer.locator("button").evaluateAll((els) => els.map((e) => e.getAttribute("aria-label") ?? ""));
          return names.includes(`${want.working} working`) && names.includes(`${want.queued} queued`);
        }, { message: `${at}: footer counts match /api/overview` })
        .toBe(true);

      // 5. the drawer opens from the footer; Escape closes it and focus returns
      const crew = footer.getByRole("button", { name: "crew ▸" });
      const drawer = page.getByRole("dialog", { name: "Crew" });
      // (7, read before the drawer hides the page from the accessibility tree)
      const dockCount = page.getByTestId("dock-count");
      const dockBefore = (await dockCount.count()) ? await dockCount.textContent() : null;
      const needName = await footer.getByRole("button", { name: /questions? needs? you$/ }).getAttribute("aria-label");
      await crew.click();
      await expect(drawer.getByRole("link").first()).toBeVisible();
      // 10. the drawer's side and width
      if (size) {
        await expect(drawer).toHaveClass(/sheet-right/);
        expect(Math.round((await drawer.boundingBox())!.width), `${at}: drawer width`).toBe(320);
      } else {
        await expect(drawer).toHaveClass(/sheet-bottom/);
      }
      // 7. a and d do nothing to the dock while the drawer is open
      await page.keyboard.press("a");
      await page.keyboard.press("d");
      await page.keyboard.press("Escape");
      await expect(drawer).toHaveCount(0);
      await expect(crew).toBeFocused();
      expect(answers, `${at}: a/d answered with the drawer open`).toEqual([]);
      if (dockBefore !== null) await expect(dockCount).toHaveText(dockBefore);
      await expect(footer.getByRole("button", { name: /questions? needs? you$/ })).toHaveAttribute("aria-label", needName!);
      // 5. `c` opens it (not typing)
      await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
      await page.keyboard.press("c");
      await expect(drawer).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(drawer).toHaveCount(0);

      // 6. `c` in the composer is a letter
      const text = page.getByRole("textbox", { name: "Message to the orchestrator" });
      await text.click();
      await text.press("c");
      await expect(text).toHaveValue("c");
      await expect(drawer).toHaveCount(0);
      await text.fill("");
      await text.blur();

      // 8. need you jumps to the oldest open decision
      await footer.getByRole("button", { name: /questions? needs? you$/ }).click();
      await expect(page.locator('ol.messages [data-waiting="true"]').first()).toBeInViewport();

      // 10. phone: 44px controls, the footer above the tab bar
      if (!size) {
        const small = await footer.locator("button, a").evaluateAll((els) =>
          els
            .filter((e) => e.getBoundingClientRect().width > 0)
            .map((e) => e.getBoundingClientRect())
            .filter((r) => r.height < 44 || r.width < 44).length,
        );
        expect(small, `${at}: footer tap targets`).toBe(0);
        const gap = await page.evaluate(
          () =>
            document.querySelector(".tabbar")!.getBoundingClientRect().top -
            document.querySelector(".chat-footer")!.getBoundingClientRect().bottom,
        );
        expect(gap, `${at}: the footer sits above the tab bar`).toBeGreaterThanOrEqual(0);
      }

      await checkPage(page, `cli chat layout ${at}`);
      if (!size || size.width === 2560) await shoot(page, "cli-chat-layout", scheme, who);
    }
  }
});

// CLI Chat Task 3 (review fix): the drawer's main job, end to end. Picking a
// needs-you run in the Crew drawer on the real Chat page must close the
// drawer, stay on Chat, and leave that run's own waiting question (its card in
// the thread) on screen once the drawer has gone.
//
// Ways it can fail, written first:
// 1. the pick navigates to the run page instead of revealing the question;
// 2. the drawer stays open (or comes back) after the pick;
// 3. the thread scrolls to the wrong card, or back to the latest when the
//    drawer closes and focus returns, so the question is off screen;
// 4. the docked decision is picked, whose thread row is only a note.
test("Crew drawer: a needs-you pick closes it and shows that question in Chat", async ({ page, request }, info) => {
  const who = info.project.name;
  await seed(request, "/_test/cli_chat_world");
  if (who === "desktop") await page.setViewportSize({ width: 2560, height: 1200 });
  await page.goto("/app/chat");
  const footer = page.getByRole("group", { name: "Status" });
  await expect(footer).toBeVisible();
  await expect(page.locator("ol.messages > li").first()).toBeVisible();

  // A needs-you run whose pending question has its own card in the thread,
  // not the docked one (its row there is the "in the box below" note). 4
  const overview = (await (await request.get("/api/overview")).json()) as {
    runs: { id: string; pending_question_id?: string | null }[];
  };
  const candidates = await page.evaluate(
    (runs) =>
      runs
        .filter((r) => r.pending_question_id)
        .map((r) => ({ run: r.id, question: r.pending_question_id! }))
        .filter(({ question }) => {
          const id = CSS.escape(question);
          const li = document.querySelector(`li[data-key="c:${id}"], li[data-key="q:${id}"]`);
          return li !== null && li.querySelector(".dock-note") === null;
        }),
    overview.runs,
  );
  expect(candidates.length, "a needs-you run with its card in the thread").toBeGreaterThan(0);
  const { run, question } = candidates[0]!;
  const card = page.locator(`li[data-key="c:${question}"], li[data-key="q:${question}"]`);

  // Start at the top of the thread, so the card is off screen until the pick reveals it.
  await page.locator(".chat-scroll").evaluate((el) => el.scrollTo({ top: 0 }));
  await expect(card).not.toBeInViewport();

  await footer.getByRole("button", { name: "crew ▸" }).click();
  const drawer = page.getByRole("dialog", { name: "Crew" });
  const pick = drawer.locator(`a[href$="/runs/${run}"]`);
  await expect(pick).toHaveAttribute("aria-label", /, Needs you$/);
  await pick.click();

  await expect(drawer).toHaveCount(0); // 2
  await expect(page).toHaveURL(/\/app\/chat$/); // 1
  await expect(card).toBeInViewport(); // 3
  // still there a moment later: the close (focus back to the footer) does not scroll it away
  await page.waitForTimeout(600);
  await expect(drawer).toHaveCount(0);
  await expect(card).toBeInViewport();
  await expect(page).toHaveURL(/\/app\/chat$/);
});

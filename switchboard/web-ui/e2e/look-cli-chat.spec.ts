import { expect, type Page, test } from "@playwright/test";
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

// 048 Task 8: this spec pins look B (the hybrid look); the terminal look has
// its own spec (look-terminal), and auto would make a desktop terminal.
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("sb.look", "hybrid"));
});

type Crew = Record<"running" | "needs_you" | "idle", string>;
type CliWorld = {
  marker: string;
  turns: string[];
  tables: { small: string; wide: string };
  crew: Record<string, Crew>;
  decisions: Record<"plan" | "permission" | "text", string>;
  eta: { done: string[]; live: string };
  rows: Record<"phone" | "lead" | "prose" | "notice", string>; // CLI Chat Task 4
  ready: Record<"long" | "short", string>; // CLI Chat Task 6
  ready_titles: Record<"long" | "short", string>; // CLI Chat Task 6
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
  // CLI Chat Task 6: one-row PR-ready cards make the thread denser, so when the card
  // still shows from the top, scroll it just past the top edge instead.
  await page.locator(".chat-scroll").evaluate((el, id) => {
    el.scrollTo({ top: 0 });
    const li = el.querySelector(`li[data-key="c:${id}"], li[data-key="q:${id}"]`)!.getBoundingClientRect();
    const box = el.getBoundingClientRect();
    if (li.top < box.bottom) el.scrollTo({ top: li.bottom - box.top + 1 });
  }, question);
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

// CLI Chat Task 4: look-B rows (spec §3.3; docs/superpowers/plans/2026-10-21-
// cli-chat-delivery-3.md). The rows world (seed_cli_rows) adds a Telegram
// user line, a reply grouped under the one before it (a long paragraph) and a
// notice after the CLI turns; the turns' "One more thing." / "Make the button
// blue." are your two lines in a row.
//
// Ways the rows can fail, written first:
// 11. an avatar, a name label or a right-hand bubble survives;
// 12. a marker is missing or wrong, or a grouped row repeats the time or the
//     marker;
// 13. the gutter or marker is not monospace, or prose is not --fs-chat, or
//     the time ("10:31 PM" in en-US) runs into the marker;
// 14. a reply's paragraph runs past the measure at 2560px;
// 15. the sr-only sender prefix is missing on a grouped row;
// 16. "via Telegram" missing on a Telegram group's first row, or shown on a
//     web row; the day separator not monospace;
// 17. the ❯ prompt marker is missing, is read by screen readers, or renames
//     the textbox.

/** The computed value of `prop` on a hidden probe styled with `css`. */
async function probe(page: Page, css: string, prop: "fontFamily" | "color"): Promise<string> {
  return page.evaluate(
    ([style, key]) => {
      const el = document.createElement("span");
      el.style.cssText = `position:absolute;visibility:hidden;${style}`;
      document.body.append(el);
      const got = getComputedStyle(el)[key as "fontFamily" | "color"];
      el.remove();
      return got;
    },
    [css, prop] as const,
  );
}

test("Chat rows read like a CLI: time gutter, markers, no avatars", async ({ page, request }, info) => {
  const who = info.project.name;
  const world = await seed<CliWorld>(request, "/_test/cli_chat_world");
  if (who === "desktop") await page.setViewportSize({ width: 2560, height: 1200 });
  const row = (id: string) => page.locator(`li[data-key="m:${id}"]`);
  const phone = row(world.rows.phone);
  const lead = row(world.rows.lead);
  const prose = row(world.rows.prose);
  const one = page.locator("li.msg", { hasText: "One more thing." });
  const blue = page.locator("li.msg", { hasText: "Make the button blue." });
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/chat");
    const at = `${scheme} ${who}`;
    await expect(lead).toBeVisible();
    const mono = await probe(page, "font-family:var(--mono)", "fontFamily");

    // 11. no avatar, no name label; full-width rows, no bubble
    await expect(page.locator(".messages .avatar, .messages .avatar-slot, .messages .msg-meta")).toHaveCount(0);
    for (const [name, li] of [["phone", phone], ["lead", lead], ["one more thing", one]] as const) {
      const edge = await li.evaluate((e) => {
        const r = e.getBoundingClientRect();
        const ol = e.closest("ol.messages")!.getBoundingClientRect();
        return { left: r.left - ol.left, right: ol.right - r.right };
      });
      expect(edge.left, `${at}: ${name} row starts at the left`).toBeLessThanOrEqual(1);
      expect(edge.right, `${at}: ${name} row reaches the right`).toBeLessThanOrEqual(1);
    }

    // 12. markers on a group's first row only; the time likewise
    await expect(phone.locator(".msg-mark")).toHaveText("›");
    await expect(one.locator(".msg-mark")).toHaveText("›");
    await expect(blue.locator(".msg-mark")).toHaveText("");
    await expect(lead.locator(".msg-mark")).toHaveText("●");
    await expect(prose.locator(".msg-mark")).toHaveText("");
    for (const li of [phone, lead]) await expect(li.locator("time.msg-gutter[datetime]")).toHaveCount(1);
    for (const li of [prose, blue]) {
      await expect(li.locator("time")).toHaveCount(0);
      await expect(li.locator(".msg-gutter")).toHaveText("");
    }
    for (const li of [phone, one, blue, lead, prose]) await expect(li.locator(".msg-mark")).toHaveAttribute("aria-hidden", "true");

    // 13. monospace gutter and marker; prose at --fs-chat
    expect(await lead.locator(".msg-gutter").evaluate((e) => getComputedStyle(e).fontFamily), `${at}: gutter font`).toBe(mono);
    expect(await lead.locator(".msg-mark").evaluate((e) => getComputedStyle(e).fontFamily), `${at}: marker font`).toBe(mono);
    for (const li of [phone, lead]) {
      const fit = await li.evaluate((e) => {
        const time = e.querySelector("time.msg-gutter")!;
        const mark = e.querySelector(".msg-mark")!.getBoundingClientRect();
        const text = document.createRange();
        text.selectNodeContents(time);
        return { right: Math.max(...[...text.getClientRects()].map((r) => r.right)), mark: mark.left };
      });
      expect(fit.right, `${at}: the time stays clear of the marker`).toBeLessThanOrEqual(fit.mark + 0.5);
    }
    const size = await lead.locator(".msg-text").evaluate((e) => getComputedStyle(e).fontSize);
    expect(size, `${at}: prose size`).toBe(who === "desktop" ? "15px" : "16px");

    // 14. at 2560px the long paragraph wraps at the measure
    if (who === "desktop") {
      const { p, w } = await prose.evaluate((li) => {
        const text = li.querySelector(".msg-text")!;
        const ruler = document.createElement("div");
        ruler.style.cssText = "width:var(--measure);height:0;visibility:hidden";
        text.append(ruler);
        const w = ruler.getBoundingClientRect().width;
        ruler.remove();
        return { p: li.querySelector(".markdown > p")!.getBoundingClientRect().width, w };
      });
      expect(p, `${at}: paragraph no wider than the measure`).toBeLessThanOrEqual(w + 1);
      expect(p, `${at}: paragraph wraps at the measure`).toBeGreaterThanOrEqual(w - 20);
    }

    // 15. every row keeps its sr-only sender
    for (const [li, name] of [[phone, "You:"], [one, "You:"], [blue, "You:"], [lead, "Orchestrator:"], [prose, "Orchestrator:"]] as const) {
      expect((await li.locator(".sr-only").first().textContent())?.startsWith(name), `${at}: ${name} prefix`).toBe(true);
    }

    // 16. via Telegram on the Telegram group's first row only, monospace
    const via = phone.locator("p.msg-dim");
    await expect(via).toHaveText("via Telegram");
    expect(await via.evaluate((e) => getComputedStyle(e).fontFamily), `${at}: via font`).toBe(mono);
    await expect(lead.locator(".msg-dim")).toHaveCount(0);
    const day = page.locator(".messages li.day button").first();
    expect(await day.evaluate((e) => getComputedStyle(e).fontFamily), `${at}: day separator font`).toBe(mono);

    // 17. the ❯ prompt marker: hidden from screen readers, monospace; the textbox keeps its name
    const prompt = page.locator("form.composer .composer-prompt");
    await expect(prompt).toHaveText("❯");
    await expect(prompt).toHaveAttribute("aria-hidden", "true");
    expect(await prompt.evaluate((e) => getComputedStyle(e).fontFamily), `${at}: prompt font`).toBe(mono);
    await expect(page.getByRole("textbox", { name: "Message to the orchestrator" })).toHaveCount(1);

    await phone.scrollIntoViewIfNeeded();
    await checkPage(page, `cli chat rows ${at}`);
    await shoot(page, "cli-chat-rows", scheme, who);
  }
});

// CLI Chat Task 5: status lines and decisions in the thread (spec §3.3). The
// rows world's notice is the thread's last line; the CLI world's open
// decisions sit in the thread (the oldest one docked below).
//
// Ways the status lines and decisions can fail, written first:
// 18. a notice is still a pill, not monospace, not dim, or not indented to
//     the body column;
// 19. a decision row in the thread keeps a box (top/right border, background
//     or radius);
// 20. an open decision has no attention tick, or a closed one has one;
// 21. the dock loses its single framed row;
// 22. desktop decision buttons are not 32px, or phone ones are under 44px;
// 23. a decision row is not indented to the body column.
test("Status lines are dim monospace; decisions are slim rows", async ({ page, request }, info) => {
  const who = info.project.name;
  const world = await seed<CliWorld>(request, "/_test/cli_chat_world");
  const sizes = who === "desktop" ? [{ width: 2560, height: 1200 }, { width: 1280, height: 800 }] : [null];
  const lead = page.locator(`li[data-key="m:${world.rows.lead}"]`);
  const bodyLeft = () => lead.locator(".msg-body").evaluate((e) => e.getBoundingClientRect().left);
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    for (const size of sizes) {
      if (size) await page.setViewportSize(size);
      const at = `${scheme} ${who}${size ? ` ${size.width}` : ""}`;
      await page.goto("/app/chat");
      await expect(lead).toBeAttached();
      const mono = await probe(page, "font-family:var(--mono)", "fontFamily");
      const dim = await probe(page, "color:var(--text-3)", "color");
      const attention = await probe(page, "color:var(--attention)", "color");

      // 18. the notice is one dim monospace line in the body column
      const notice = page.locator(".messages li.notice-row .notice-line", { hasText: "finished · 13m 23s" });
      await notice.scrollIntoViewIfNeeded();
      await expect(notice).toBeVisible();
      await expect(page.locator(".messages .notice-pill")).toHaveCount(0);
      const line = await notice.evaluate((e) => {
        const s = getComputedStyle(e);
        return { font: s.fontFamily, color: s.color, left: e.getBoundingClientRect().left };
      });
      expect(line.font, `${at}: notice font`).toBe(mono);
      expect(line.color, `${at}: notice colour`).toBe(dim);
      expect(Math.abs(line.left - (await bodyLeft())), `${at}: notice in the body column`).toBeLessThanOrEqual(1);

      // 19. no box around a decision in the thread
      const boxes = await page.locator(".messages li.approval-item .action-card").evaluateAll((els) =>
        els.map((e) => {
          const s = getComputedStyle(e);
          return [s.borderTopWidth, s.borderRightWidth, s.borderBottomWidth, s.backgroundColor, s.borderTopLeftRadius].join(" ");
        }),
      );
      expect(boxes.length, `${at}: decisions in the thread`).toBeGreaterThan(0);
      for (const b of boxes) expect(b, `${at}: a decision row's box`).toBe("0px 0px 0px rgba(0, 0, 0, 0) 0px");
      const notes = await page.locator(".messages li.approval-item.notice").evaluateAll((els) =>
        els.map((e) => getComputedStyle(e).backgroundColor),
      );
      for (const bg of notes) expect(bg, `${at}: a card notice's background`).toBe("rgba(0, 0, 0, 0)");

      // 20. the attention tick on open decisions only
      const waiting = await page.locator('.messages li.approval-item[data-waiting="true"] .action-card.compact').evaluateAll((els) =>
        els.map((e) => [getComputedStyle(e).borderLeftWidth, getComputedStyle(e).borderLeftColor]),
      );
      expect(waiting.length, `${at}: open decisions in the thread`).toBeGreaterThan(0);
      for (const [width, colour] of waiting) {
        expect(width, `${at}: tick width`).toBe("2px");
        expect(colour, `${at}: tick colour`).toBe(attention);
      }
      const closed = await page.locator('.messages li.approval-item:not([data-waiting="true"]) .action-card').evaluateAll((els) =>
        els.map((e) => [getComputedStyle(e).borderLeftWidth, getComputedStyle(e).borderLeftColor]),
      );
      for (const [width, colour] of closed) {
        expect(width === "0px" || colour === "rgba(0, 0, 0, 0)", `${at}: no tick on a closed decision (${width} ${colour})`).toBe(true);
      }

      // 21. the dock keeps one framed row
      const dock = page.getByRole("region", { name: "Needs your answer" });
      await expect(dock.locator(".compact-row")).toHaveCount(1);
      const frame = await page.locator(".decision-dock").evaluate((e) => parseFloat(getComputedStyle(e).borderTopWidth));
      expect(frame, `${at}: the dock's frame`).toBeGreaterThan(0);

      // 22. 32px buttons with a mouse, 44px on touch
      const heights = await page.locator(".messages .compact-action").evaluateAll((els) =>
        els.filter((e) => e.getBoundingClientRect().width > 0).map((e) => e.getBoundingClientRect().height),
      );
      expect(heights.length, `${at}: decision buttons in the thread`).toBeGreaterThan(0);
      for (const h of heights) {
        if (who === "desktop") expect(Math.round(h), `${at}: desktop button height`).toBe(32);
        else expect(h, `${at}: phone button height`).toBeGreaterThanOrEqual(44);
      }

      // 23. decision rows start at the body column
      const first = page.locator('.messages li.approval-item[data-waiting="true"] .action-card').first();
      await first.scrollIntoViewIfNeeded();
      const cardLeft = await first.evaluate((e) => e.getBoundingClientRect().left);
      expect(Math.abs(cardLeft - (await bodyLeft())), `${at}: decision in the body column`).toBeLessThanOrEqual(1);

      await checkPage(page, `cli chat lines ${at}`);
      if (!size || size.width === 2560) await shoot(page, "cli-chat-lines", scheme, who);
    }
  }
});

// CLI Chat Task 6: a PR-ready card's buttons share its title's line
// (docs/superpowers/plans/2026-10-21-cli-chat-pr-ready-row.md). The ready
// world (seed_cli_ready) adds two live deliveries: one whose title is long
// enough to be cut at every width (2560 too), and "Notebooks". The card's
// heading is "PR ready: " and the task's full title, cut by CSS; its title
// attribute holds all of it. At 800px the buttons still keep the cut title's
// line (the title shrinks before they wrap).
//
// Ways the PR-ready row can fail, written first:
// 24. at desktop width the buttons sit on a second line under the title;
// 25. a long title wraps to more lines, or pushes the buttons off the row,
//     instead of ending in "…";
// 26. on a phone the title loses its single line, or a button is outside the
//     card, or the page scrolls sideways;
// 27. the card loses its name ("PR ready"), its `PR ready:` heading or one of
//     its three buttons;
// 28. desktop buttons are not 32px, or phone ones are under 44px.
type Box = { top: number; bottom: number; left: number; right: number; height: number };
type ReadyRow = {
  card: Box;
  title: Box & {
    whiteSpace: string;
    textOverflow: string;
    lineHeight: number;
    scrollWidth: number;
    clientWidth: number;
    text: string;
    tip: string | null;
  };
  buttons: Box[];
};

test("PR-ready rows keep their buttons on the title's line", async ({ page, request }, info) => {
  const who = info.project.name;
  const world = await seed<CliWorld>(request, "/_test/cli_chat_world");
  const sizes =
    who === "desktop" ? [{ width: 2560, height: 1200 }, { width: 1280, height: 800 }, { width: 800, height: 800 }] : [null];
  const card = (id: string) => page.locator(`li[data-key="d:${id}"] article[aria-label="PR ready"]`);
  const row = (id: string): Promise<ReadyRow> =>
    card(id).evaluate((e) => {
      const box = (el: Element) => {
        const r = el.getBoundingClientRect();
        return { top: r.top, bottom: r.bottom, left: r.left, right: r.right, height: r.height };
      };
      const h3 = e.querySelector("h3.action-title")!;
      const s = getComputedStyle(h3);
      return {
        card: box(e),
        title: {
          ...box(h3),
          whiteSpace: s.whiteSpace,
          textOverflow: s.textOverflow,
          lineHeight: parseFloat(s.lineHeight),
          scrollWidth: h3.scrollWidth,
          clientWidth: h3.clientWidth,
          text: h3.textContent ?? "",
          tip: h3.getAttribute("title"),
        },
        buttons: [...e.querySelectorAll(".action-choices button")].map(box),
      };
    });
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    for (const size of sizes) {
      if (size) await page.setViewportSize(size);
      const at = `${scheme} ${who}${size ? ` ${size.width}` : ""}`;
      await page.goto("/app/chat");
      await expect(card(world.ready.short)).toBeAttached();

      for (const [name, id] of [["long", world.ready.long], ["short", world.ready.short]] as const) {
        const it = card(id);
        await it.scrollIntoViewIfNeeded();
        await expect(it).toBeVisible();
        // 27. the card's name, its heading and its three buttons
        await expect(it.getByRole("heading", { name: /^PR ready:/ })).toHaveCount(1);
        for (const label of ["Review", "Open PR", "Ask for changes"]) {
          await expect(it.getByRole("button", { name: label, exact: true }), `${at} ${name}: ${label}`).toHaveCount(1);
        }
        // (soft: one run lists every way the row is off)
        const r = await row(id);
        const where = `${at} ${name}`;
        expect(r.buttons, `${where}: three buttons`).toHaveLength(3);
        // 24. desktop: the buttons on the title's line, to its right, the last at the card's right edge
        if (size) {
          for (const b of r.buttons) {
            expect.soft(b.top < r.title.bottom && b.bottom > r.title.top, `${where}: button on the title's line`).toBe(true);
            expect.soft(b.left, `${where}: button right of the title`).toBeGreaterThanOrEqual(r.title.right - 0.5);
          }
          expect.soft(Math.abs(r.card.right - r.buttons[2]!.right), `${where}: last button at the card's right edge`).toBeLessThanOrEqual(1);
        }
        // 25, 26. one line that ends in an ellipsis; the full title on hover
        expect.soft(r.title.whiteSpace, `${where}: title white-space`).toBe("nowrap");
        expect.soft(r.title.textOverflow, `${where}: title text-overflow`).toBe("ellipsis");
        expect.soft(r.title.height, `${where}: title is one line`).toBeLessThanOrEqual(1.6 * r.title.lineHeight);
        const full = `PR ready: ${world.ready_titles[name]}`;
        expect.soft(r.title.tip, `${where}: the full title on hover`).toBe(full);
        expect.soft(r.title.text, `${where}: the heading's text is the full title`).toBe(full);
        if (name === "short") expect.soft(r.title.scrollWidth, `${where}: a short title is not cut`).toBeLessThanOrEqual(r.title.clientWidth);
        else expect.soft(r.title.scrollWidth, `${where}: the long title is cut`).toBeGreaterThan(r.title.clientWidth);
        // 26. every button inside the card
        for (const b of r.buttons) {
          expect.soft(b.left, `${where}: button inside the card (left)`).toBeGreaterThanOrEqual(r.card.left - 0.5);
          expect.soft(b.right, `${where}: button inside the card (right)`).toBeLessThanOrEqual(r.card.right + 0.5);
          expect.soft(b.top, `${where}: button inside the card (top)`).toBeGreaterThanOrEqual(r.card.top - 0.5);
          expect.soft(b.bottom, `${where}: button inside the card (bottom)`).toBeLessThanOrEqual(r.card.bottom + 0.5);
        }
        // 28. 32px with a mouse, 44px on touch
        for (const b of r.buttons) {
          if (who === "desktop") expect.soft(Math.round(b.height), `${where}: desktop button height`).toBe(32);
          else expect.soft(b.height, `${where}: phone button height`).toBeGreaterThanOrEqual(44);
        }
      }

      await card(world.ready.long).scrollIntoViewIfNeeded();
      await checkPage(page, `cli chat ready ${at}`);
      if (!size || size.width === 2560) await shoot(page, "cli-chat-ready", scheme, who);
    }
  }
});

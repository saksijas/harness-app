import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// 088 T10 (spec 2026-11-17-088 §3, §6): the Crew desk's Asks tab at phone and
// desktop width, dark and light, against tests/e2e/look_server.py
// /_test/crew_desk_world: a stored `crew needs` snapshot with every group, a
// verdict ask you may approve, Ana's slice and a partial read. Each project
// rules on its own two T1 asks (dark: Apply default, Slack posted; light:
// Apply default, Slack not posted). The verdict is only looked at, never
// approved (that would run gh).
//
// Ways it can fail, written first:
// 1. the groups come out of order, or a group shows another person's asks;
// 2. a T2 card offers Apply default or a bulk checkbox (a T2 is ruled alone);
// 3. a card still offers Take recommendation, Forward or Reverse (dropped);
// 4. Apply default gives no confirmation, the wrong one, or the card stays;
// 5. "Slack not posted" comes without its Retry Slack;
// 6. another person's slice shows a button (it is read-only);
// 7. the verdict dialog misses the class, the sha or the diff stat, or
//    approves on open;
// 8. the bulk bar does not count the picked asks;
// 9. the partial read hides that something was not read;
// 10. a refused answer loses the typed text, or hides crew's reason;
// 11. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

type Ids = Record<"past" | "open", string>;

const GROUPS = ["Needs you", "Past due", "Open", "Alarms", "Decided without you"];
const card = (page: Page, title: string) =>
  page.getByRole("article", { name: "Crew ask" }).filter({ has: page.getByRole("heading", { name: title, exact: true }) });

test("Crew desk, Asks tab", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed<Record<string, Ids>>(request, "/_test/crew_desk_world"))[who]!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/crew");
    await expect(page.getByRole("heading", { level: 1, name: "Crew desk" })).toBeVisible();
    await expect(page.getByRole("navigation", { name: "Crew desk sections" }).getByRole("link", { name: "Asks" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    // 1. the groups, in order
    await expect(page.locator("main h2")).toHaveText(GROUPS.map((g) => new RegExp(`^${g} \\d+$`)));
    await expect(page.getByText("the onboarding copy")).toHaveCount(0); // Ana's
    // 9. the partial read
    await expect(page.getByText("Not read: the alarms: Linear timed out")).toBeVisible();

    // 2. a T2 card: Answer, no Apply default, no checkbox
    const t2 = card(page, "the ledger's database (NEW-100)");
    await expect(t2.getByRole("button", { name: "Answer" })).toBeVisible();
    await expect(t2.getByRole("button", { name: "Apply default" })).toHaveCount(0);
    await expect(t2.getByRole("checkbox")).toHaveCount(0);
    // 3. nothing dropped is offered anywhere
    for (const gone of ["Take recommendation", "Forward", "Reverse"])
      await expect(page.getByRole("button", { name: gone })).toHaveCount(0);

    await checkPage(page, `crew desk ${scheme} ${who}`);
    await shoot(page, "crew-desk", scheme, who);

    // 10. Answer: focus goes to the box; a refusal keeps the text and says why
    await t2.getByRole("button", { name: "Answer" }).click();
    const box = t2.getByLabel("Your answer");
    await expect(box).toBeFocused();
    await box.fill("refuse: keep SQLite");
    await t2.getByRole("button", { name: "Send answer" }).click();
    await expect(t2).toContainText("Crew refused");
    await expect(t2).toContainText("already ruled: keep SQLite (Mustafa, in writing)");
    await expect(box).toHaveValue("refuse: keep SQLite");
    await checkPage(page, `crew refused ${scheme} ${who}`);
    await shoot(page, "crew-desk-refused", scheme, who, { fullPage: false });
    await t2.getByRole("button", { name: "Cancel" }).click();
    await expect(t2.getByRole("button", { name: "Answer" })).toBeFocused();

    // 7. the verdict dialog: class, PR, head sha, diff stat; Keep it closes it
    await card(page, "the LTV cap verdict (NEW-101)").getByRole("button", { name: "Approve verdict" }).click();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog).toContainText("money-path");
    await expect(dialog).toContainText("#7 Sizer: cap the LTV at 80%");
    await expect(dialog).toContainText("abc1234");
    await expect(dialog).toContainText("+12 −3 · 2 files");
    await checkPage(page, `crew verdict ${scheme} ${who}`);
    await shoot(page, "crew-desk-verdict", scheme, who, { fullPage: false });
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(dialog).toHaveCount(0);

    // 8. the bulk bar counts the picked asks
    const bar = page.getByRole("group", { name: "Apply defaults" });
    await card(page, "the export format (NEW-106)").getByRole("checkbox", { name: "Pick for Apply defaults" }).check();
    await expect(bar.getByRole("button", { name: "Apply defaults (1)" })).toBeVisible();
    await checkPage(page, `crew bulk ${scheme} ${who}`);
    await shoot(page, "crew-desk-bulk", scheme, who, { fullPage: false });
    await bar.getByRole("button", { name: "Clear" }).click();
    await expect(bar).toHaveCount(0);

    // 4, 5. Apply default: the toast, and the card leaves
    const title = scheme === "dark" ? ids.past : ids.open;
    await card(page, title).getByRole("button", { name: "Apply default" }).click();
    if (scheme === "dark") {
      await expect(page.getByText("Ruled on Linear and posted to #slop.")).toBeVisible();
    } else {
      const toast = page.locator("[data-sonner-toast]").filter({ hasText: "Ruled on Linear. Slack not posted." });
      await expect(toast).toBeVisible();
      await expect(toast.getByRole("button", { name: "Retry Slack" })).toBeVisible();
      await shoot(page, "crew-desk-slack", scheme, who, { fullPage: false });
      // it stays until used or closed (axe misreads sonner's stacked toast mid-move)
      await toast.getByRole("button", { name: "Close toast" }).click();
      await expect(toast).toHaveCount(0);
    }
    await expect(card(page, title)).toHaveCount(0);

    // the confirmation toasts leave first (axe misreads a toast mid-fade)
    await expect(page.locator("[data-sonner-toast]")).toHaveCount(0, { timeout: 15_000 });

    // 6. Ana's slice: read-only
    await page.getByLabel("Whose asks").selectOption("Ana");
    const theirs = card(page, "the onboarding copy (NEW-109)");
    await expect(theirs).toContainText("Theirs to rule.");
    await expect(page.locator("main article").getByRole("button")).toHaveCount(0);
    await expect(page.getByRole("checkbox")).toHaveCount(0);
    await checkPage(page, `crew theirs ${scheme} ${who}`);
    await shoot(page, "crew-desk-theirs", scheme, who);
  }
});

// 088 T18: the Loops, Fleet and Tick log tabs and the loop detail, against
// /_test/crew_view_world: six policy loops (running, idle near its ceiling,
// parked, two stopped `off`, stopped by an error), crew's fleet read and the
// tick log. Each project starts its own held loop (dark only); Stop my crew
// now is confirmed and kept; the desktop's light pass pauses and resumes.
//
// Ways it can fail, written first:
// 1. a loop row misses its role, its state word, its context bar or the
//    tick's next step, or shows another loop's;
// 2. a live loop offers Start, or a held or stopped one does not;
// 3. Stop my crew now stops without asking, or its consequence is wrong;
// 4. the detail offers a message box or a composer (a loop is never steered),
//    or misses the transcript;
// 5. the fleet offers a button, or mixes people;
// 6. the tick log is oldest first;
// 7. sideways scroll or an axe failure, light or dark, phone or desktop.

type View = { loops: string[]; start: Record<string, string> };
const loopRow = (page: Page, name: string) =>
  page.getByRole("row").filter({ has: page.getByRole("link", { name, exact: true }) });

test("Crew desk, Loops, Fleet and Tick log", async ({ page, request }, info) => {
  const who = info.project.name;
  const view = await seed<View>(request, "/_test/crew_view_world");
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/crew/loops");
    const tabs = page.getByRole("navigation", { name: "Crew desk sections" });
    await expect(tabs.getByRole("link")).toHaveText(["Asks", "Loops", "Fleet", "Tick log"]);
    await expect(tabs.getByRole("link", { name: "Loops" })).toHaveAttribute("aria-current", "page");

    // 1. six loops: a table; role, state, context, next step
    const table = page.getByRole("table", { name: "Your loops" });
    await expect(table.getByRole("link")).toHaveText(view.loops);
    const b1 = loopRow(page, "mustafa-b1");
    await expect(b1).toContainText("Builder");
    await expect(b1).toContainText("Running");
    await expect(b1.getByRole("meter", { name: "Context" })).toHaveAttribute("aria-valuetext", "123k of 300k");
    await expect(b1).toContainText("keep b1");
    await expect(loopRow(page, "mustafa-b2").getByRole("meter")).toHaveAttribute("aria-valuetext", /262k of 300k, near cap/);
    const r1 = loopRow(page, "mustafa-reviewer1");
    await expect(r1).toContainText("Reviewer");
    await expect(r1).toContainText("Parked");
    await expect(r1).toContainText("hold reviewer1: parked (requests) until 16:00");
    await expect(loopRow(page, "mustafa-qa1")).toContainText("Stopped");
    await expect(loopRow(page, "mustafa-qa1")).toContainText("error: rate limited 3 times");
    // 2. Start on held and stopped loops only
    await expect(b1.getByRole("button", { name: /^Start/ })).toHaveCount(0);
    await expect(r1.getByRole("button", { name: "Start mustafa-reviewer1" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Pause my crew" })).toBeVisible();
    await checkPage(page, `crew loops ${scheme} ${who}`);
    await shoot(page, "crew-desk-loops", scheme, who);

    // 3. Stop my crew now asks first; Keep it stops nothing
    await page.getByRole("button", { name: "Stop my crew now" }).click();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog).toContainText("Each of your loops stops now and stays off until you start it.");
    await checkPage(page, `crew stop ${scheme} ${who}`);
    await shoot(page, "crew-desk-stop", scheme, who, { fullPage: false });
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(dialog).toHaveCount(0);
    await expect(b1).toContainText("Running");

    // 2. Start on this project's held loop
    if (scheme === "dark") {
      const held = view.start[who]!;
      await loopRow(page, held).getByRole("button", { name: `Start ${held}` }).click();
      await expect(page.getByText(`Starting ${held}.`)).toBeVisible();
      await expect(page.locator("[data-sonner-toast]")).toHaveCount(0, { timeout: 15_000 });
    }

    // 4. the detail: the transcript, no message box
    await page.getByRole("link", { name: "mustafa-b1", exact: true }).click();
    await expect(page).toHaveURL(/\/crew\/loops\/mustafa-b1$/);
    await expect(page.getByRole("heading", { level: 2, name: "mustafa-b1" })).toBeVisible();
    await expect(page.locator(".agent-transcript").getByText("Pulled NEW-12, building the retry budget.")).toBeVisible();
    await expect(page.locator(".crew-loop-facts")).toContainText("keep b1");
    await expect(page.locator("main textarea")).toHaveCount(0);
    await expect(page.getByRole("textbox")).toHaveCount(0);
    await expect(page.getByRole("button", { name: /^(Send|Steer|Ask)/ })).toHaveCount(0);
    await checkPage(page, `crew loop ${scheme} ${who}`);
    await shoot(page, "crew-desk-loop", scheme, who);

    // 5. the fleet: read-only, grouped by person
    await page.goto("/app/crew/fleet");
    await expect(page.locator("main h2")).toHaveText([/^Michael 2$/, /^Mustafa 2$/]);
    const michael = page.getByRole("region", { name: /^Michael/ });
    await expect(michael).toContainText("michael-b2");
    await expect(michael).toContainText("RAPTOR");
    await expect(michael).not.toContainText("mustafa-b1");
    await expect(page.locator(".crew-fleet").getByRole("button")).toHaveCount(0);
    await checkPage(page, `crew fleet ${scheme} ${who}`);
    await shoot(page, "crew-desk-fleet", scheme, who);

    // 6. the tick log, newest first
    await page.goto("/app/crew/ticks");
    const lines = page.getByRole("list", { name: "Tick lines" }).getByRole("listitem");
    await expect(lines.first()).toContainText("hold qa2: off (Mustafa)");
    await expect(lines.last()).toContainText("keep b1");
    await checkPage(page, `crew ticks ${scheme} ${who}`);
    await shoot(page, "crew-desk-ticks", scheme, who);
  }

  // Pause, then Resume (desktop, last: the host is shared by both projects)
  if (who === "desktop") {
    await page.goto("/app/crew/loops");
    await page.getByRole("button", { name: "Pause my crew" }).click();
    await expect(page.getByText("Your crew is paused.")).toBeVisible();
    await expect(page.getByRole("button", { name: "Resume" })).toBeVisible();
    await expect(page.getByText("Loops you stopped stay off until you start them.")).toBeVisible();
    await expect(page.locator("[data-sonner-toast]")).toHaveCount(0, { timeout: 15_000 });
    await checkPage(page, `crew paused light ${who}`);
    await shoot(page, "crew-desk-paused", "light", who);
    await page.getByRole("button", { name: "Resume" }).click();
    await expect(page.getByRole("button", { name: "Pause my crew" })).toBeVisible();
  }
});

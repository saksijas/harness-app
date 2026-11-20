import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// 088 T10 (spec 2026-11-17-088 §3, §6): the Crew desk's Asks tab at phone and
// desktop width, dark and light, against tests/e2e/look_server.py
// /_test/crew_desk_world: a stored `crew needs` snapshot with every group, a
// verdict ask you may approve, Ana's slice and a partial read. Each project
// rules on its own two T1 asks (dark: the default, Slack posted; light:
// the default, Slack not posted). The verdict is only looked at, never
// approved (that would run gh).
//
// Ways it can fail, written first:
// 1. the groups come out of order, or a group shows another person's asks;
// 2. a T2 card offers a default or a bulk checkbox (a T2 is ruled alone),
//    or hides its options or its answer box behind a click;
// 3. a card still offers Take recommendation, Forward or Reverse (dropped);
// 4. submitting the default gives no confirmation, the wrong one, or the
//    card stays;
// 5. "Slack not posted" comes without its Retry Slack;
// 6. another person's slice shows a button (it is read-only);
// 7. the verdict dialog misses the class, the sha or the diff stat, or
//    approves on open;
// 8. the bulk bar does not count the picked asks;
// 9. the partial read hides that something was not read;
// 10. a refused answer loses the typed text, or hides crew's reason;
// 11. sideways scroll or an axe failure, light or dark, phone or desktop;
// 12. the verdict card does not say which PR is approved (title, author,
//     stat, description, files, link), or an option and typed words both go.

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
    await page.goto("/app/crew/asks"); // 089: Asks left /crew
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

    // 2. a T2 card: its options and the answer box are there at once; no
    // default is picked, so Submit answer waits; no checkbox
    const t2 = card(page, "the ledger's database (NEW-100)");
    await expect(t2).toContainText("Postgres 16 or keep SQLite for the ledger?");
    await expect(t2).not.toContainText("options:");
    await expect(t2.getByRole("radio")).toHaveCount(2);
    await expect(t2.getByRole("radio", { name: "Postgres 16" })).not.toBeChecked();
    const box = t2.getByLabel("Or write your own answer");
    await expect(box).toBeVisible();
    await expect(t2.getByRole("button", { name: "Submit answer" })).toBeDisabled();
    await expect(t2.getByRole("button", { name: "Apply default" })).toHaveCount(0);
    await expect(t2.getByRole("checkbox")).toHaveCount(0);
    // 12. the verdict card says what is approved: the PR's title is in the
    // dialog, its author, stat, description and files on the card
    const verdict = card(page, "the LTV cap verdict (NEW-101)");
    await expect(verdict).toContainText("Approve PR #7 for the money-path class.");
    await expect(verdict).toContainText("by ana-dev · +12 −3 · 2 files · asked at abc1234");
    await expect(verdict).toContainText("Caps the loan-to-value ratio at 80% in the sizer.");
    await expect(verdict.getByRole("listitem")).toHaveText([/packages\/sizer\/src\/cap\.ts\s*\+10 −3/, /cap\.test\.ts\s*\+2 −0/]);
    await expect(verdict.getByRole("link", { name: /Open PR #7 on GitHub/ })).toHaveAttribute("href", "https://github.com/jo-solutions/platform/pull/7");
    await verdict.getByRole("button", { name: "Show more" }).click();
    await expect(verdict.getByRole("button", { name: "Show less" })).toHaveAttribute("aria-expanded", "true");
    await verdict.getByRole("button", { name: "Show less" }).click();
    // 3. nothing dropped is offered anywhere
    for (const gone of ["Take recommendation", "Forward", "Reverse"])
      await expect(page.getByRole("button", { name: gone })).toHaveCount(0);

    await checkPage(page, `crew desk ${scheme} ${who}`);
    await shoot(page, "crew-desk", scheme, who);

    // 10. picking an option enables Submit; typing takes the pick back (one
    // answer goes out); a refusal keeps the text and says why
    await t2.getByRole("radio", { name: "keep SQLite" }).check();
    await expect(t2.getByRole("button", { name: "Submit answer" })).toBeEnabled();
    await box.fill("refuse: keep SQLite");
    await expect(t2.getByRole("radio", { name: "keep SQLite" })).not.toBeChecked();
    await t2.getByRole("button", { name: "Submit answer" }).click();
    await expect(t2).toContainText("Crew refused");
    await expect(t2).toContainText("already ruled: keep SQLite (Mustafa, in writing)");
    await expect(box).toHaveValue("refuse: keep SQLite");
    await checkPage(page, `crew refused ${scheme} ${who}`);
    await shoot(page, "crew-desk-refused", scheme, who, { fullPage: false });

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
    // (the default is the picked option, marked Default: Submit applies it)
    await expect(card(page, title).getByRole("radio", { name: /Default$/ })).toBeChecked();
    await card(page, title).getByRole("button", { name: "Submit answer" }).click();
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

// 089 (088 T18's crew view, folded): the Supervisor tab, an agent page and
// Fleet, against /_test/crew_view_world: six policy loops (running, idle
// near its ceiling, parked, two stopped `off`, stopped by an error), crew's
// fleet read and the tick log (its newest tick failed once). Each project
// starts its own held loop (dark only); Stop my crew now is confirmed and
// kept; the desktop's light pass pauses and resumes.
//
// Ways it can fail, written first:
// 1. Needs attention misses an ask that needs you, the error stop, the park,
//    a held loop or the newest tick's failure, or lists a loop that is fine;
// 2. an attention row or an agent card leads anywhere but where it is handled;
// 3. a card misses its role, state, what it is doing or its last tick;
// 4. the agent page shows another loop's ticks, oldest first, or another
//    loop's attention;
// 5. a live loop offers Start, or a held one does not;
// 6. Stop my crew now stops without asking, or its consequence is wrong;
// 7. the agent page offers a message box or a composer (never steered), or
//    misses the transcript;
// 8. an 088 link (/crew/loops, /crew/loops/<name>, /crew/ticks) is a dead end;
// 9. the fleet offers a button, or mixes people;
// 10. sideways scroll or an axe failure, light or dark, phone or desktop.

type View = { loops: string[]; start: Record<string, string> };
const attention = (page: Page) => page.getByRole("list", { name: "Needs attention" }).getByRole("listitem");
const agentCard = (page: Page, short: string) =>
  page.getByRole("region", { name: /^Agents/ }).getByRole("link").filter({ has: page.getByText(short, { exact: true }) });

test("Crew desk, Supervisor, agent page and Fleet", async ({ page, request }, info) => {
  const who = info.project.name;
  const view = await seed<View>(request, "/_test/crew_view_world");
  await seed(request, "/_test/crew_desk_world");
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/crew");
    const tabs = page.getByRole("navigation", { name: "Crew desk sections" });
    await expect(tabs.getByRole("link")).toHaveText(["Supervisor", "Asks", "Fleet"]);
    await expect(tabs.getByRole("link", { name: "Supervisor" })).toHaveAttribute("aria-current", "page");
    await expect(page.getByRole("heading", { level: 2, name: "Mustafa · Supervisor" })).toBeVisible();

    // 1. what needs you: the T2 ask, the newest tick's failure, the error stop, the park
    const items = attention(page);
    await expect(items.filter({ hasText: "Needs you" }).first()).toContainText("the ledger's database (NEW-100)");
    await expect(items.filter({ hasText: /^Tick failed/ })).toHaveText([/error: cannot reach Linear/]);
    await expect(items.filter({ hasText: /^Stopped/ })).toHaveText([/qa1: error: rate limited 3 times/]);
    await expect(items.filter({ hasText: /^Parked/ })).toHaveText([/reviewer1: requests/]);
    // (the held loops are not counted: each project starts one meanwhile)
    await expect(items.filter({ hasText: /\bb1\b|\bb2\b/ })).toHaveCount(0); // running and idle need nothing

    // 3. a card per agent: role, state, its work, its last tick
    const b1 = agentCard(page, "b1");
    await expect(b1).toContainText("Builder");
    await expect(b1).toContainText("Running");
    await expect(b1).toContainText("Last tick");
    await expect(b1).toContainText("keep b1");
    await expect(agentCard(page, "qa1")).toContainText("error: rate limited 3 times");
    await expect(page.getByRole("list", { name: "Tick lines" }).getByRole("listitem").first()).toContainText("error: cannot reach Linear");
    await checkPage(page, `crew supervisor ${scheme} ${who}`);
    await shoot(page, "crew-desk-supervisor", scheme, who);

    // 6. Stop my crew now asks first; Keep it stops nothing
    await page.getByRole("button", { name: "Stop my crew now" }).click();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog).toContainText("Each of your loops stops now and stays off until you start it.");
    await checkPage(page, `crew stop ${scheme} ${who}`);
    await shoot(page, "crew-desk-stop", scheme, who, { fullPage: false });
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(dialog).toHaveCount(0);
    await expect(b1).toContainText("Running");

    // 2. an ask's row opens its group on Asks
    await items.filter({ hasText: "Needs you" }).first().getByRole("link").click();
    await expect(page).toHaveURL(/\/crew\/asks#crew-group-t2$/);
    await expect(page.getByRole("heading", { level: 2, name: /^Needs you/ })).toBeInViewport();
    await page.goto("/app/crew");

    // 2, 4, 5. the error stop's row opens qa1's page: its attention, its ticks, Start
    await attention(page).filter({ hasText: /^Stopped/ }).getByRole("link").click();
    await expect(page).toHaveURL(/\/crew\/agent\/mustafa-qa1$/);
    await expect(page.getByRole("heading", { level: 2, name: "qa1 · QA" })).toBeVisible();
    await expect(attention(page)).toHaveText([/Stopped\s*qa1: error: rate limited 3 times/]);
    await expect(page.getByRole("list", { name: "Tick lines" }).getByRole("listitem")).toHaveText([/hold qa1: error: rate limited 3 times/]);
    await expect(page.getByRole("button", { name: "Start" })).toBeVisible();

    // 4, 5, 7. b1's page: its ticks only, no attention, no Start, the transcript, no message box
    await page.getByRole("link", { name: "Supervisor", exact: true }).first().click();
    await agentCard(page, "b1").click();
    await expect(page).toHaveURL(/\/crew\/agent\/mustafa-b1$/);
    await expect(page.getByRole("heading", { level: 2, name: "b1 · Builder" })).toBeVisible();
    await expect(page.getByText("Nothing needs you")).toBeVisible();
    await expect(page.getByRole("list", { name: "Tick lines" }).getByRole("listitem")).toHaveText([/keep b1/]);
    await expect(page.getByRole("button", { name: /^Start/ })).toHaveCount(0);
    await expect(page.locator(".agent-transcript").getByText("Pulled NEW-12, building the retry budget.")).toBeVisible();
    await expect(page.locator("main textarea")).toHaveCount(0);
    await expect(page.getByRole("textbox")).toHaveCount(0);
    await expect(page.getByRole("button", { name: /^(Send|Steer|Ask)/ })).toHaveCount(0);
    await checkPage(page, `crew agent ${scheme} ${who}`);
    await shoot(page, "crew-desk-agent", scheme, who);

    // 5. Start on this project's held loop, from its page
    if (scheme === "dark") {
      const held = view.start[who]!;
      await page.goto(`/app/crew/agent/${held}`);
      await page.getByRole("button", { name: "Start" }).click();
      await expect(page.getByText(`Starting ${held}.`)).toBeVisible();
      await expect(page.locator("[data-sonner-toast]")).toHaveCount(0, { timeout: 15_000 });
    }

    // 8. the 088 links land on the new pages
    await page.goto("/app/crew/loops/mustafa-b2");
    await expect(page).toHaveURL(/\/crew\/agent\/mustafa-b2$/);
    await page.goto("/app/crew/loops");
    await expect(page).toHaveURL(/\/app\/crew$/);
    await page.goto("/app/crew/ticks");
    await expect(page).toHaveURL(/\/app\/crew#crew-ticks$/);
    await expect(page.getByRole("heading", { level: 2, name: "Latest ticks" })).toBeInViewport();

    // 9. the fleet: read-only, grouped by person
    await page.goto("/app/crew/fleet");
    await expect(page.locator("main h2")).toHaveText([/^Michael 2$/, /^Mustafa 2$/]);
    const michael = page.getByRole("region", { name: /^Michael/ });
    await expect(michael).toContainText("michael-b2");
    await expect(michael).toContainText("RAPTOR");
    await expect(michael).not.toContainText("mustafa-b1");
    await expect(page.locator(".crew-fleet").getByRole("button")).toHaveCount(0);
    await checkPage(page, `crew fleet ${scheme} ${who}`);
    await shoot(page, "crew-desk-fleet", scheme, who);
  }

  // Pause, then Resume (desktop, last: the host is shared by both projects)
  if (who === "desktop") {
    await page.goto("/app/crew");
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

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

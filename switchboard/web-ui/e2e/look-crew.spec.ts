import { expect, test } from "@playwright/test";
import { checkPage, needChromium, shoot } from "./look";

// 052 Task 7 (spec 2026-11-03-052 Controls): Home's Fleet section at phone
// and desktop width, dark and light. crew is turned on with the fake crew
// (tests/e2e/look_server.py, /_test/crew_world: drained, two PRs in the
// captain queue) and off again at the end, so the specs after this one see
// Home as before. Nothing is posted to crew: the Stop all confirm is only
// opened and cancelled.
//
// Ways it can fail, written first:
// 1. the section is missing, or drain's state (who, why) is wrong;
// 2. Undrain or Stop all is missing, or Stop all fires without its confirm;
// 3. the captain queue loses its order or a reason;
// 4. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

test("Home's Fleet section", async ({ page, request }, info) => {
  const who = info.project.name;
  expect((await request.post("/_test/crew_world", { data: {} })).ok()).toBeTruthy();
  try {
    for (const scheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.goto("/app/");
      const fleet = page.getByRole("region", { name: "Fleet" });
      await expect(fleet).toBeVisible();
      await expect(fleet).toContainText("on since 2026-11-03 20:00 UTC by saksijas: night");
      await expect(fleet.getByRole("button", { name: "Undrain" })).toBeVisible();
      const queue = fleet.getByRole("list", { name: "Captain queue" });
      await expect(queue.getByRole("listitem")).toHaveCount(2);
      await expect(queue.getByRole("listitem").first()).toContainText("#45");
      await expect(queue.getByRole("listitem").first()).toContainText("migration:");
      await expect(queue.getByRole("listitem").nth(1)).toContainText("stacked on crew/12");
      await fleet.scrollIntoViewIfNeeded();
      await checkPage(page, `fleet ${scheme} ${who}`);
      await shoot(page, "crew-home", scheme, who);

      await fleet.getByRole("button", { name: "Stop all" }).click();
      const confirm = fleet.getByRole("group", { name: "Confirm stop all" });
      await expect(confirm).toContainText("Every running run is interrupted");
      await checkPage(page, `fleet confirm ${scheme} ${who}`);
      await shoot(page, "crew-confirm", scheme, who);
      await confirm.getByRole("button", { name: "Cancel" }).click();
      await expect(fleet.getByRole("button", { name: "Stop all" })).toBeVisible();
    }
  } finally {
    await request.post("/_test/crew_off", { data: {} });
  }
});

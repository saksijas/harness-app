import { expect, test } from "@playwright/test";
import { checkPage, needChromium, shoot } from "./look";

// 054 Task 7 (spec 2026-11-03-054 §1, §2): Home's Scorecard tile and
// Settings → Advanced → Knobs, at phone and desktop width, dark and light.
// crew is turned on with the fake crew (tests/e2e/look_server.py,
// /_test/protocol_world: retries moved by crew to 2 by a kept trial, helpers
// per task on trial (054 v1.2), the review model pinned) and off again at the end, so the specs after this one see Home and
// Settings as before. Nothing is pinned here: the toggles are only looked at.
//
// Ways it can fail, written first:
// 1. the tile is missing beside the Gate, or a row (Gate k/n, fix rounds,
//    tokens per merged PR, time to merge) is missing;
// 2. the Knobs card is missing, a knob's bounds or state is wrong, or the
//    pinned knob's toggle is not on;
// 3. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

test("Scorecard and Knobs", async ({ page, request }, info) => {
  const who = info.project.name;
  expect((await request.post("/_test/protocol_world", { data: {} })).ok()).toBeTruthy();
  try {
    for (const scheme of ["dark", "light"] as const) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.goto("/app/");
      const tile = page.getByRole("region", { name: "Scorecard" });
      await expect(tile).toBeVisible();
      for (const row of ["Gate", "Merged PRs", "Fix rounds per delivery", "Tokens per merged PR", "Time to merge"]) {
        await expect(tile.getByText(row, { exact: true })).toBeVisible();
      }
      await expect(tile).toContainText(/\d{4}-\d{2}-\d{2} UTC/);
      await tile.scrollIntoViewIfNeeded();
      await checkPage(page, `scorecard ${scheme} ${who}`);
      await shoot(page, "protocol-home", scheme, who);

      await page.goto("/app/settings/advanced");
      const card = page.getByRole("region", { name: "Knobs" });
      await expect(card).toBeVisible();
      const list = card.getByRole("list", { name: "Knobs" });
      // core/knobs.KNOBS: 054's eight, then review.github_rounds (055),
      // code_graph.rebuild_debounce_s and compose.max_parallel_builders (013)
      await expect(list.getByRole("listitem")).toHaveCount(11);
      const retry = list.getByRole("listitem").filter({ hasText: "Retries per task" });
      await expect(retry).toContainText("1–5");
      await expect(retry).toContainText("moved by crew");
      await expect(retry).toContainText("Last trial kept on 2026-11-04: 3 → 2");
      const helpers = list.getByRole("listitem").filter({ hasText: "helpers.max_per_task" });
      await expect(helpers).toContainText(/On trial: \d → \d until 2026-11-04 23:00 UTC/);
      const judge = list.getByRole("listitem").filter({ hasText: "Review model (PR judge)" });
      await expect(judge.getByRole("checkbox", { name: /Pin/ })).toBeChecked();
      await checkPage(page, `knobs ${scheme} ${who}`);
      await shoot(page, "protocol-knobs", scheme, who);
    }
  } finally {
    await request.post("/_test/protocol_off", { data: {} });
  }
});

import { expect, test } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// 050 Task 3 (spec 2026-11-03-048-050 §5, §8 Look): a failed task's card
// ("what is going on") on its task page and on its run's agent view. Each
// project reads its own rows (tests/e2e/look_server.py, /_test/situation_world).
//
// Ways it can fail, written first:
// 1. the card is missing (or its three buttons: 050 Tasks 7 and 10), or shows the error kind's code instead of words;
// 2. the failing command or its exit code is missing;
// 3. the agent view of the run has no card;
// 4. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

type Ids = Record<"task" | "run" | "title", string>;

test("a failed task's card", async ({ page, request }, info) => {
  const who = info.project.name;
  const s = (await seed<Record<string, Ids>>(request, "/_test/situation_world"))[who]!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto(`/app/tasks/${s.task}`);
    const card = page.getByRole("region", { name: "What is going on" });
    await expect(card).toBeVisible();
    await expect(card).toContainText("Failed: the agent process crashed");
    await expect(card).toContainText("$ uv run pytest -q");
    await expect(card).toContainText("exit 1");
    await expect(card.getByRole("button", { name: "Explain" })).toBeVisible();
    // 050 Task 7: Retry offered (its failure question offers retry), Resume
    // disabled with Core's reason
    await expect(card.getByRole("button", { name: "Retry" })).toBeEnabled();
    await expect(card.getByRole("button", { name: "Resume" })).toBeDisabled();
    await expect(card).toContainText("Resume: nothing is stopped or paused");
    // 050 Task 10: Start over, its confirm (opened and kept, never sent)
    await expect(card.getByRole("button", { name: "Start over" })).toBeEnabled();
    await card.getByRole("button", { name: "Start over" }).click();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog).toContainText("A new task starts from fresh main");
    await checkPage(page, `situation start over ${scheme} ${who}`);
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(dialog).toBeHidden();
    await checkPage(page, `situation task ${scheme} ${who}`);
    await shoot(page, "situation-task", scheme, who);

    await page.goto(`/app/agents/${s.run}`);
    await expect(page.getByRole("region", { name: "What is going on" })).toContainText("exit 1");
    await checkPage(page, `situation agent ${scheme} ${who}`);
  }
});

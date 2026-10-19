import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// Pair Task 23: the Worktrees page. Each project acts on its own four tasks
// with real git worktrees (tests/e2e/look_server.py, /_test/worktrees_world).
//
// Ways it can fail, written first:
// 1. Clean up shown on a live row;
// 2. Clean up without a confirm, or Keep it still removing;
// 3. the row still listed after a cleanup (or the directory kept: the API says);
// 4. sideways scroll on a phone, or an axe failure, light or dark;
// 5. New task here opens New task for no repo.

needChromium();

type Trees = Record<"live" | "idle" | "leftover" | "clean", string>;

/** The row of this project's task (the two projects share one daemon). */
const rowOf = (page: Page, what: string, who: string) =>
  page.getByRole("row").filter({ hasText: `${what} build for ${who}` });

test("the list: states, disk, dirty; no Clean up on a live run", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed<Record<string, Trees>>(request, "/_test/worktrees_world"))[who]!;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/worktrees");
    await expect(page.getByRole("heading", { level: 1, name: "Worktrees" })).toBeVisible();

    // 1. a running task: Working, no Clean up
    const live = rowOf(page, "Live", who);
    await expect(live).toBeVisible();
    await expect(live.getByText("Working")).toBeVisible();
    await expect(live.getByRole("button", { name: "Clean up" })).toHaveCount(0);
    await expect(live.getByRole("link", { name: "Open task" })).toHaveAttribute("href", `/app/tasks/${ids.live}`);

    // a resting task with an edit: Clean up and Dirty
    const idle = rowOf(page, "Resting", who);
    await expect(idle.getByRole("button", { name: "Clean up" })).toBeVisible();
    await expect(idle.getByText("Yes", { exact: true })).toBeVisible();

    // a closed task's worktree still on disk
    const left = rowOf(page, "Closed", who);
    await expect(left.getByText("leftover")).toBeVisible();
    await expect(left.getByRole("button", { name: "Clean up" })).toBeVisible();

    // 4. no sideways scroll, no axe failure
    await checkPage(page, `worktrees-${scheme}`);
    await shoot(page, "t23-worktrees", scheme, who);
  }
});

test("Clean up asks first, then the row and the directory go", async ({ page, request }, info) => {
  const who = info.project.name;
  const ids = (await seed<Record<string, Trees>>(request, "/_test/worktrees_world"))[who]!;
  await page.goto("/app/worktrees");
  const clean = rowOf(page, "Throwaway", who);
  await clean.getByRole("button", { name: "Clean up" }).click();
  const dialog = page.getByRole("alertdialog");
  await expect(dialog).toContainText(
    "Close Throwaway build for " + who + " and remove its worktree? The branch and its commits stay; the plan is kept.",
  );
  await shoot(page, "t23-confirm", "light", who);
  // 2. Keep it removes nothing
  await dialog.getByRole("button", { name: "Keep it" }).click();
  await expect(clean).toBeVisible();
  const still = await (await request.get("/api/worktrees")).json();
  expect(still.rows.map((r: { task_id: string }) => r.task_id)).toContain(ids.clean);
  // confirm
  await clean.getByRole("button", { name: "Clean up" }).click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Close and remove" }).click();
  // 3. gone from the page, the API and the task is cancelled
  await expect(clean).toHaveCount(0);
  const after = await (await request.get("/api/worktrees")).json();
  expect(after.rows.map((r: { task_id: string }) => r.task_id)).not.toContain(ids.clean);
  expect((await (await request.get(`/api/tasks/${ids.clean}`)).json()).status).toBe("cancelled");

  // a leftover is swept with its own question
  const left = rowOf(page, "Closed", who);
  await left.getByRole("button", { name: "Clean up" }).click();
  await expect(page.getByRole("alertdialog")).toContainText(`Remove the leftover worktree of Closed build for ${who}?`);
  await page.getByRole("alertdialog").getByRole("button", { name: "Remove worktree" }).click();
  await expect(left).toHaveCount(0);

  // the live and resting rows are untouched
  await expect(rowOf(page, "Live", who)).toBeVisible();
  await expect(rowOf(page, "Resting", who)).toBeVisible();
  // the toasts fade first (axe reads them mid-fade)
  await expect(page.locator("[data-sonner-toast]")).toHaveCount(0, { timeout: 15_000 });
  await checkPage(page, "worktrees-after");
  await shoot(page, "t23-worktrees-after", "light", who);
});

test("a live run is refused by the server too", async ({ request }, info) => {
  const ids = (await seed<Record<string, Trees>>(request, "/_test/worktrees_world"))[info.project.name]!;
  const refused = await request.post("/api/worktrees/cleanup", { data: { task_id: ids.live } });
  expect(refused.status()).toBe(409);
});

test("New task here opens New task for the row's repo", async ({ page }, info) => {
  await page.goto("/app/worktrees");
  await rowOf(page, "Resting", info.project.name).getByRole("button", { name: "New task here" }).click();
  const dialog = page.getByRole("dialog", { name: "New task" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByLabel("Repository")).toHaveValue("app");
});

import { existsSync } from "node:fs";
import { type APIRequestContext, chromium, expect, test } from "@playwright/test";

// Phase 2 browser flow against the real daemon (tests/e2e/p2_server.py).
// Each Phase 2 task adds its test here, fenced `// P2 Task <n>`.

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

type Steps = Record<string, unknown>[];

async function control(request: APIRequestContext, path: string, data?: unknown) {
  const response = data === undefined ? await request.post(path) : await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()} ${await response.text()}`).toBeTruthy();
  return response.json();
}

async function finish(request: APIRequestContext, project: string, suite: string, steps: Steps) {
  const { match, rendered } = await control(request, "/_test/finish", { project, suite, steps });
  expect(match, rendered).toBe(true);
}

// P2 Task 4: the watched PRs (P2e Task 5: on Tasks, under the Watching PRs filter).
// Ways it can fail, written first:
// 1. the Inbox lists no watch, or a stopped one;
// 2. Stop does not stop the watch on the server, or leaves the row;
// 3. a parked watch has no Re-watch, or Re-watch leaves it parked;
// 4. the list scrolls the page sideways at 390px.
test("watched PRs: list, Re-watch, Stop, no sideways scroll", async ({ page, request }, info) => {
  await control(request, "/_test/watch_world");
  await page.goto("/app/tasks?view=watching"); // P2e Task 5: the watch list is Tasks › Watching PRs
  const rows = page.getByRole("list", { name: "Watched pull requests" }).getByRole("listitem");
  await expect(rows).toHaveCount(2);
  // P2e Task 4: each watch is a PR row (state word, #n, checks, comments)
  const seven = rows.filter({ hasText: /#7(?!\d)/ });
  const nine = rows.filter({ hasText: /#9(?!\d)/ });
  await expect(seven.locator(".pr-state")).toHaveText("Open");
  await expect(seven).toContainText("Checks passed");
  await expect(seven).toContainText("2 open comments");
  await expect(nine).toContainText("Watching paused");
  await expect(nine).toContainText("Last error: failed");
  const listed = (await rows.allTextContents()).map((t) => t.replace(/\s+/g, " ").trim());
  const sideways = await page.evaluate(
    () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
  );
  expect(sideways).toBe(false);

  await nine.getByRole("button", { name: "Re-watch octo/app#9" }).click();
  await expect(nine).not.toContainText("Watching paused"); // P2e Task 4
  await expect(nine.locator(".pr-state")).toHaveText("Open");
  await expect(nine.getByRole("button", { name: /Re-watch/ })).toHaveCount(0);

  await seven.getByRole("button", { name: "Stop watching octo/app#7" }).click();
  // P2e Task 10 fix round 2: the stop waits out its 5 s Undo window, then the row leaves
  await expect(rows.filter({ hasText: /#7(?!\d)/ })).toHaveCount(1);
  await expect(rows.filter({ hasText: /#7(?!\d)/ })).toHaveCount(0, { timeout: 12_000 });
  await expect(rows).toHaveCount(1);
  await finish(request, info.project.name, "watches", [
    { step: "watch list", rows: listed, sideways },
  ]);
});
// end P2 Task 4

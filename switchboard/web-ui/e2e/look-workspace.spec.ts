import { expect, test, type Locator, type Page } from "@playwright/test";
import { checkPage, needChromium, seed, shoot } from "./look";

// workspace Task 5 (spec 2026-10-28-workspace-ui §6, Look spec part 1): the
// Workspace place, its tree and the phone list. Each project acts on its own
// five tasks with real git worktrees (tests/e2e/look_server.py,
// /_test/workspace_world).
//
// Ways it can fail, written first:
// 9. sideways scroll of the page on a phone (the tree, a session or a
//    worktree screen), or an axe failure, light or dark;
// 10. a state dot that disagrees between the tree and the session header;
// and for this slice's own pieces:
// a. a session missing from its worktree, an ended run listed as live, or
//    its "1 earlier" lost;
// b. an agent's last line (untrusted text) rendered as markup;
// c. "Needs you" showing a row with nothing waiting, "Running" dropping a
//    running row;
// d. the tree not following a run's status without a reload;
// e. the keyboard unable to reach and open a session (desktop);
// f. a phone tap target under 44 px, or a worktree row under 56 px.

needChromium();

type Name = "running" | "waiting" | "idle" | "failed" | "flip";
type Ids = Record<Name | `${Name}Run` | `${Name}Title`, string>;
const STATES: [Name, string][] = [
  ["running", "Running"],
  ["waiting", "Needs you"],
  ["idle", "Idle"],
  ["failed", "Failed"],
];

const tree = (page: Page) => page.getByRole("tree", { name: "Worktrees and sessions" });
const worktreeRow = (page: Page, title: string) => tree(page).getByRole("treeitem", { name: new RegExp(`^${title}`) });
const sessionRow = (page: Page, runId: string) => tree(page).locator(`[data-run="${runId}"]`);
const dotOf = (scope: Locator) => scope.locator(".ws-dot").first();

async function ids(request: Parameters<typeof seed>[0], who: string): Promise<Ids> {
  return (await seed<Record<string, Ids>>(request, "/_test/workspace_world"))[who]!;
}

test("the tree: worktrees, sessions and their states; text stays text", async ({ page, request }, info) => {
  const who = info.project.name;
  const s = await ids(request, who);
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto("/app/workspace");
    await expect(page.getByRole("heading", { level: 1, name: "Workspace" })).toBeVisible();
    await expect(tree(page).getByRole("treeitem", { name: /^app/ }).first()).toBeVisible();
    await expect(tree(page).getByRole("treeitem", { name: /^main/ }).first()).toBeVisible();
    // a. each session under its worktree, with its state
    for (const [name, word] of STATES) {
      await expect(worktreeRow(page, s[`${name}Title`])).toBeVisible();
      await expect(dotOf(sessionRow(page, s[`${name}Run`]))).toHaveAttribute("aria-label", word);
    }
    await expect(sessionRow(page, s.runningRun)).toContainText("Writing the failing test now.");
    // the waiting task's ended run is folded behind "1 earlier"
    const waiting = worktreeRow(page, s.waitingTitle);
    await expect(sessionRow(page, `r_look_ws_waiting_old_${who}`)).toHaveCount(0);
    await waiting.getByRole("treeitem", { name: "1 earlier" }).click();
    await expect(dotOf(sessionRow(page, `r_look_ws_waiting_old_${who}`))).toHaveAttribute("aria-label", "Ended");
    // b. the hostile last line is plain text (the server's steps.clean keeps "one")
    await expect(sessionRow(page, s.idleRun)).toContainText("one");
    await expect(tree(page).locator("img")).toHaveCount(0);
    // f. touch targets
    if (who === "phone") {
      const height = await worktreeRow(page, s.runningTitle).locator(".ws-row").first().evaluate((e) => e.getBoundingClientRect().height);
      expect(height).toBeGreaterThanOrEqual(56);
      for (const h of await page.locator(".ws-filters button").evaluateAll((els) => els.map((e) => e.getBoundingClientRect().height)))
        expect(h).toBeGreaterThanOrEqual(44);
    }
    // 9. no sideways scroll, no axe failure
    await checkPage(page, `workspace-${scheme}`);
    await shoot(page, "workspace-tree", scheme, who);
  }
});

test("the session header shows the tree's state for every session", async ({ page, request }, info) => {
  const who = info.project.name;
  const s = await ids(request, who);
  for (const [name, word] of STATES) {
    await page.goto("/app/workspace");
    const row = sessionRow(page, s[`${name}Run`]);
    const treeState = await dotOf(row).getAttribute("data-state");
    await row.click();
    await expect(page).toHaveURL(new RegExp(`/app/workspace/s/${s[`${name}Run`]}$`));
    const head = page.locator(".ws-session-head");
    await expect(head.getByRole("heading", { level: 1 })).toHaveText(s[`${name}Title`]);
    // 10. the same word and the same glyph as the tree
    await expect(dotOf(head)).toHaveAttribute("aria-label", word);
    await expect(dotOf(head)).toHaveAttribute("data-state", treeState!);
    if (who === "desktop") {
      // the tree stays beside the session, its row marked as the one open
      await expect(row).toHaveAttribute("aria-selected", "true");
      await expect(dotOf(row)).toHaveAttribute("data-state", treeState!);
    } else {
      await expect(tree(page)).toHaveCount(0); // a phone shows one screen
      await expect(head.getByRole("link", { name: "Back to Workspace" })).toBeVisible();
    }
  }
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto(`/app/workspace/s/${s.runningRun}`);
    await expect(page.locator(".ws-session-head").getByText("Skips permissions")).toBeVisible();
    await checkPage(page, `workspace-session-${scheme}`); // 9
    await shoot(page, "workspace-session", scheme, who);
    await page.goto(`/app/workspace/w/${s.running}`);
    await expect(page.getByRole("heading", { level: 1, name: s.runningTitle })).toBeVisible();
    await checkPage(page, `workspace-worktree-${scheme}`); // 9
    await shoot(page, "workspace-worktree", scheme, who);
  }
});

test("the filters: Needs you and Running", async ({ page, request }, info) => {
  const s = await ids(request, info.project.name);
  await page.goto("/app/workspace");
  const filters = page.getByRole("group", { name: "Show" });
  await filters.getByRole("button", { name: "Needs you" }).click();
  await expect(filters.getByRole("button", { name: "Needs you" })).toHaveAttribute("aria-pressed", "true");
  await expect(worktreeRow(page, s.waitingTitle)).toBeVisible();
  for (const name of ["running", "idle", "failed"] as const) await expect(worktreeRow(page, s[`${name}Title`])).toHaveCount(0);
  await filters.getByRole("button", { name: "Running" }).click();
  await expect(worktreeRow(page, s.runningTitle)).toBeVisible();
  for (const name of ["waiting", "idle", "failed"] as const) await expect(worktreeRow(page, s[`${name}Title`])).toHaveCount(0);
  await checkPage(page, "workspace-filter");
  await filters.getByRole("button", { name: "All" }).click();
  await expect(worktreeRow(page, s.idleTitle)).toBeVisible();
});

test("the tree follows a run's status live", async ({ page, request }, info) => {
  const s = await ids(request, info.project.name);
  await page.goto("/app/workspace");
  const row = sessionRow(page, s.flipRun);
  await expect(dotOf(row)).toHaveAttribute("aria-label", "Running");
  const flipped = await request.post("/_test/workspace_flip", { data: { run_id: s.flipRun } });
  expect(flipped.ok()).toBeTruthy();
  // d. no reload: the live stream's run.status refreshes the tree
  await expect(dotOf(row)).toHaveAttribute("aria-label", "Idle", { timeout: 10_000 });
});

test("the keyboard reaches and opens a session", async ({ page, request }, info) => {
  test.skip(info.project.name === "phone", "a phone has no keyboard");
  const s = await ids(request, info.project.name);
  await page.goto("/app/workspace");
  const first = tree(page).getByRole("treeitem").first();
  await first.focus();
  await expect(first).toBeFocused();
  // e. ↓ walks the rows until the running session has focus, Enter opens it
  const target = sessionRow(page, s.runningRun);
  for (let i = 0; i < 400 && !(await target.evaluate((e) => e === document.activeElement)); i++) await page.keyboard.press("ArrowDown");
  await expect(target).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(new RegExp(`/app/workspace/s/${s.runningRun}$`));
  // ← closes the open worktree row and keeps focus on it
  const wt = worktreeRow(page, s.runningTitle);
  await wt.focus();
  await expect(wt).toHaveAttribute("aria-expanded", "true");
  await page.keyboard.press("ArrowLeft");
  await expect(wt).toHaveAttribute("aria-expanded", "false");
  await expect(target).toHaveCount(0);
  await page.keyboard.press("ArrowRight");
  await expect(target).toBeVisible();
});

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

// 048 Task 8: this spec pins look B (the hybrid look); the terminal look has
// its own spec (look-terminal), and auto would make a desktop terminal.
test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("sb.look", "hybrid"));
});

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
    // workspace Task 7: the chip sits under the header (spec §5), not in it
    await expect(page.getByRole("region", { name: "Session" }).getByText("Skips permissions")).toBeVisible();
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

// workspace Task 6 (Look spec part 2): the session view. Each project reads
// its own two runs (tests/e2e/look_server.py, /_test/workspace_transcript_world).
//
// Ways it can fail, written first:
// 1. a message cut, or a heading, list or box diagram mangled (the seeded
//    300-line recap with a box diagram is checked line by line);
// 2. a tool card that won't expand, or an Edit without a diff; a preview
//    that can't load the whole body;
// 3. a file:line link that goes nowhere, or a path outside the worktree
//    that becomes a link;
// 4. a live message that doesn't appear within 2 s, or that appears twice
//    after a reconnect;
// 5. the view jumping to the bottom while the operator reads scrollback
//    (the "Jump to latest" pill shows instead);
// 6. 2000 entries that make the page slow (the DOM stays under 150 rows,
//    and scrolling to the top loads older pages).

type Talk = Record<"task" | "run" | "longTask" | "longRun", string>;
const DIAGRAM = ["┌──────────┐     ┌──────────┐", "│  daemon  │ ──▶ │  sqlite  │", "└──────────┘     └──────────┘"];
const RECAP_LINES = 280;

async function talks(request: Parameters<typeof seed>[0], who: string): Promise<Talk> {
  return (await seed<Record<string, Talk>>(request, "/_test/workspace_transcript_world"))[who]!;
}
const transcript = (page: Page) => page.getByRole("log", { name: "Transcript" });
/** A tool card by its head button's name. (053: `has` is queried inside the
 * card, so it takes the button's own locator, not one that starts at the
 * transcript: that looked for a transcript inside the card, and never matched.) */
const toolCard = (page: Page, name: RegExp) =>
  transcript(page).locator(".ws-tool").filter({ has: page.getByRole("button", { name }) });
const rowsInDom = (page: Page) => transcript(page).locator("[data-index]").count();
async function say(request: Parameters<typeof seed>[0], runId: string, text: string) {
  const r = await request.post("/_test/workspace_say", { data: { run_id: runId, text } });
  expect(r.ok()).toBeTruthy();
}

test("the recap renders whole: headings, list, diagram, every line", async ({ page, request }, info) => {
  const who = info.project.name;
  const t = await talks(request, who);
  await page.goto(`/app/workspace/s/${t.run}`);
  const recap = transcript(page).locator("[data-kind='assistant']").filter({ hasText: "Line 1 of the recap." });
  await recap.scrollIntoViewIfNeeded();
  // 1. real heading levels (h2 down), the list, the diagram kept as written
  await expect(recap.getByRole("heading", { level: 2, name: "Recap" })).toBeVisible();
  await expect(recap.getByRole("heading", { level: 3, name: "Plan" })).toBeVisible();
  await expect(recap.getByRole("listitem")).toHaveText(["write the test", "make it pass"]);
  expect(await recap.locator("pre.md-diagram").textContent()).toBe(DIAGRAM.join("\n"));
  const text = (await recap.textContent()) ?? "";
  for (let n = 1; n <= RECAP_LINES; n++) expect(text, `line ${n}`).toContain(`Line ${n} of the recap.`);
  // 3. a worktree path links to its file view; a path outside it does not
  const link = recap.getByRole("link", { name: "src/app.py:12" });
  await expect(link).toHaveAttribute("href", `/app/workspace/w/${t.task}?file=src%2Fapp.py&line=12`);
  await expect(recap.getByRole("link", { name: /etc\/passwd/ })).toHaveCount(0);
  await expect(recap).toContainText("/etc/passwd:1");
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await checkPage(page, `workspace-transcript-${scheme}`);
    await shoot(page, "workspace-transcript", scheme, who);
  }
});

test("tool cards expand: the Edit's diff, a result, a preview loaded whole", async ({ page, request }, info) => {
  const who = info.project.name;
  const t = await talks(request, who);
  await page.goto(`/app/workspace/s/${t.run}`);
  // 2. collapsed by default, one line each; 44 px on a phone
  const edit = transcript(page).getByRole("button", { name: /^Edit src\/app\.py/ });
  await edit.scrollIntoViewIfNeeded();
  await expect(edit).toHaveAttribute("aria-expanded", "false");
  if (who === "phone") expect((await edit.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  await edit.click();
  await expect(edit).toHaveAttribute("aria-expanded", "true");
  const card = toolCard(page, /^Edit src\/app\.py/);
  await expect(card.locator(".ws-diff [data-op='-']")).toHaveText(/x = 1/);
  await expect(card.locator(".ws-diff [data-op='+']")).toHaveText(/x = 2/);
  await expect(card).toContainText("The file was updated.");
  const read = transcript(page).getByRole("button", { name: /^Read src\/app\.py/ });
  await read.click();
  await expect(toolCard(page, /^Read src\/app\.py/)).toContainText("1: import os");
  const bash = transcript(page).getByRole("button", { name: /^Run pytest -q/ });
  await bash.scrollIntoViewIfNeeded();
  await bash.click();
  const run = toolCard(page, /^Run pytest -q/);
  await expect(run).toContainText(/Showing the first 16 KB of \d+ KB\./);
  await expect(run).not.toContainText("END OF OUTPUT");
  await run.getByRole("button", { name: "Load the full output" }).click();
  await expect(run).toContainText("END OF OUTPUT");
  await checkPage(page, "workspace-tools");
  await shoot(page, "workspace-tools", "light", who);
});

test("a live message shows within 2 s, once, also after a reconnect", async ({ page, context, request }, info) => {
  const t = await talks(request, info.project.name);
  await page.goto(`/app/workspace/s/${t.run}`);
  await expect(transcript(page)).toContainText("Done. The tests pass.");
  // 4. at the bottom: a new message shows, within 2 s
  await say(request, t.run, `Live hello for ${info.project.name}`);
  const hello = transcript(page).getByText(`Live hello for ${info.project.name}`, { exact: true });
  await expect(hello).toBeVisible({ timeout: 2_000 });
  // the stream drops and comes back: nothing twice, nothing lost
  await context.setOffline(true);
  await say(request, t.run, `While away for ${info.project.name}`);
  await context.setOffline(false);
  const away = transcript(page).getByText(`While away for ${info.project.name}`, { exact: true });
  await expect(away).toBeVisible({ timeout: 15_000 });
  await say(request, t.run, `After for ${info.project.name}`);
  await expect(transcript(page).getByText(`After for ${info.project.name}`, { exact: true })).toBeVisible({ timeout: 5_000 });
  await expect(hello).toHaveCount(1);
  await expect(away).toHaveCount(1);
});

test("2000 entries: a small DOM, older pages on the way up, no jump while reading", async ({ page, request }, info) => {
  const t = await talks(request, info.project.name);
  await page.goto(`/app/workspace/s/${t.longRun}`);
  await expect(transcript(page).getByText("Entry 2000", { exact: true })).toBeVisible();
  // 6. only the rows near the view are in the DOM
  expect(await rowsInDom(page)).toBeLessThan(150);
  // 5. reading scrollback: a new message does not move the view
  const box = transcript(page);
  await box.evaluate((el) => el.scrollBy(0, -1500));
  await page.waitForTimeout(300);
  const before = await box.evaluate((el) => el.scrollTop);
  await say(request, t.longRun, `Arrived while reading for ${info.project.name}`);
  const pill = page.getByRole("button", { name: /Jump to latest \(1 new\)/ });
  await expect(pill).toBeVisible({ timeout: 5_000 });
  expect(Math.abs((await box.evaluate((el) => el.scrollTop)) - before)).toBeLessThan(4);
  await pill.click();
  await expect(transcript(page).getByText(`Arrived while reading for ${info.project.name}`)).toBeVisible();
  await expect(pill).toHaveCount(0);
  // 6. scrolling to the top loads older pages until the first entry
  const first = transcript(page).getByText("Entry 1", { exact: true });
  for (let i = 0; i < 60 && !(await first.isVisible()); i++) {
    await box.evaluate((el) => el.scrollTo(0, 0));
    await page.waitForTimeout(250);
  }
  await expect(first).toBeVisible();
  expect(await rowsInDom(page)).toBeLessThan(150);
  await checkPage(page, "workspace-long");
});

test("find searches the data and scrolls to the hit", async ({ page, request }, info) => {
  const t = await talks(request, info.project.name);
  await page.goto(`/app/workspace/s/${t.longRun}`);
  await expect(transcript(page).getByText("Entry 2000", { exact: true })).toBeVisible();
  if (info.project.name === "desktop") {
    await page.keyboard.press("/");
    await expect(page.getByRole("searchbox", { name: "Find in transcript" })).toBeFocused();
  } else {
    await page.getByRole("button", { name: "Find" }).click();
  }
  await page.getByRole("searchbox", { name: "Find in transcript" }).fill("Entry 1999");
  await page.keyboard.press("Enter");
  await expect(page.getByText("1 of 1")).toBeVisible();
  await expect(transcript(page).locator("[data-hit='true']")).toContainText("Entry 1999");
});

// workspace Task 7 (Look spec part 3): the composer and the session's
// controls. Each project drives its own composed task's agent
// (/_test/workspace_control_world) and reads a manual task's idle session
// (/_test/workspace_world).
//
// Ways it can fail, written first:
// 7. a composer that the phone keyboard covers, Send under 44 px, or a
//    message sent twice on a double tap;
// 8. Stop or Take over without a confirm, or Take over shown on a manual
//    task.

type Ctl = Record<"composed" | "agent" | "agentRun" | "agentTitle", string>;
async function ctls(request: Parameters<typeof seed>[0], who: string): Promise<Ctl> {
  return (await seed<Record<string, Ctl>>(request, "/_test/workspace_control_world"))[who]!;
}
const controlOf = async (request: Parameters<typeof seed>[0], task: string) =>
  (await (await request.get(`/api/tasks/${task}/control`)).json()) as { paused: boolean; by: string | null };

test("the composer: one message per double tap, 44 px Send, never under the keyboard", async ({ page, request }, info) => {
  const who = info.project.name;
  const c = await ctls(request, who);
  await page.goto(`/app/workspace/s/${c.agentRun}`);
  const box = page.getByRole("textbox", { name: /^Message the/ });
  const send = page.getByRole("button", { name: "Send", exact: true });
  await box.fill(`Double tap for ${who}`);
  // 7. a double tap sends once
  await send.dblclick();
  const sent = transcript(page).getByText(`Double tap for ${who}`, { exact: true });
  await expect(sent).toBeVisible({ timeout: 5_000 });
  await page.waitForTimeout(1_000);
  await expect(sent).toHaveCount(1);
  await expect(box).toHaveValue("");
  if (who === "phone") {
    expect((await send.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    // the composer stays in the visual viewport with the box focused
    await box.focus();
    const bottom = await page.locator(".ws-composer").evaluate((el) => el.getBoundingClientRect().bottom);
    const visible = await page.evaluate(() => (window.visualViewport?.height ?? window.innerHeight) + (window.visualViewport?.offsetTop ?? 0));
    expect(bottom).toBeLessThanOrEqual(visible + 1);
  }
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await checkPage(page, `workspace-composer-${scheme}`);
    await shoot(page, "workspace-composer", scheme, who);
  }
});

test("Stop and Take over ask first; a manual task has no Take over", async ({ page, request }, info) => {
  const who = info.project.name;
  const c = await ctls(request, who);
  const s = await ids(request, who);
  // 8. a manual task's session: no Take over
  await page.goto(`/app/workspace/s/${s.idleRun}`);
  await expect(page.getByRole("textbox", { name: /^Message the/ })).toBeVisible();
  await page.waitForLoadState("networkidle");
  await expect(page.getByRole("button", { name: "Take over" })).toHaveCount(0);

  await page.goto(`/app/workspace/s/${c.agentRun}`);
  // Stop: the agent is running its turn (the composer test's message)
  const stop = page.getByRole("button", { name: "Stop", exact: true });
  if (await stop.isVisible()) {
    await stop.click();
    const dialog = page.getByRole("alertdialog");
    await expect(dialog).toBeVisible();
    await dialog.getByRole("button", { name: "Keep it" }).click();
    await expect(dialog).toHaveCount(0);
  }
  // Take over: asks; Keep it pauses nothing
  await page.getByRole("button", { name: "Take over" }).click();
  const ask = page.getByRole("alertdialog");
  await expect(ask).toBeVisible();
  await shoot(page, "workspace-take-over", "light", who, { fullPage: false }); // the dialog stays open
  await ask.getByRole("button", { name: "Keep it" }).click();
  expect((await controlOf(request, c.agent)).paused).toBe(false);
  await page.getByRole("button", { name: "Take over" }).click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Take over" }).click();
  await expect(page.getByRole("button", { name: "Hand back" })).toBeVisible();
  expect(await controlOf(request, c.agent)).toMatchObject({ paused: true, by: "operator" });
  await checkPage(page, "workspace-taken-over");
  await page.getByRole("button", { name: "Hand back" }).click();
  await expect(page.getByRole("button", { name: "Take over" })).toBeVisible();
  expect((await controlOf(request, c.agent)).paused).toBe(false);
});

// workspace Task 8: the worktree panel. Each project reads its own task with
// commits, changes and a PR watch (/_test/workspace_panel_world).
//
// Ways it can fail, written first:
// a. a changed file, a commit or a check missing from its tab;
// b. a diff wider than the phone widening the page (only the diff scrolls),
//    or Wrap lines not wrapping it;
// c. the panel not beside the session on a desktop;
// d. an axe failure, light or dark.

type Panel = Record<"task" | "run" | "title", string>;
async function panels(request: Parameters<typeof seed>[0], who: string): Promise<Panel> {
  return (await seed<Record<string, Panel>>(request, "/_test/workspace_panel_world"))[who]!;
}

test("the worktree panel: changes, a wide diff, commits and checks", async ({ page, request }, info) => {
  const who = info.project.name;
  const p = await panels(request, who);
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.goto(`/app/workspace/w/${p.task}`);
    await expect(page.getByRole("heading", { level: 1, name: p.title })).toBeVisible();
    // a. the changes, then a diff
    const files = page.getByRole("list", { name: "Changed files" });
    // committed and changed files first, then untracked (changed_files' order)
    await expect(files.getByRole("button")).toHaveText([/README\.md/, /src\/app\.py/, /notes\.txt/]);
    await checkPage(page, `workspace-panel-${scheme}`);
    await shoot(page, "workspace-panel", scheme, who);
    await files.getByRole("button", { name: /src\/app\.py/ }).click();
    const diff = page.getByLabel("Diff of src/app.py");
    await expect(diff.locator("[data-op='+']").first()).toContainText("x = 3");
    // b. the long line scrolls inside the diff, never the page
    expect(await diff.evaluate((el) => el.scrollWidth > el.clientWidth)).toBe(true);
    await checkPage(page, `workspace-diff-${scheme}`);
    await shoot(page, "workspace-diff", scheme, who);
    await page.getByRole("button", { name: "Wrap lines" }).click();
    expect(await diff.evaluate((el) => el.scrollWidth > el.clientWidth + 1)).toBe(false);
    await page.goBack();
    await expect(files).toBeVisible();
    // a. commits and checks
    await page.getByRole("tab", { name: /Commits/ }).click();
    await expect(page.getByRole("list", { name: "Commits" }).getByRole("listitem")).toHaveCount(2);
    await page.getByRole("tab", { name: "PR" }).click();
    await expect(page.getByRole("list", { name: "Checks" }).getByRole("listitem")).toHaveText([/Passed\s*test/, /Failed\s*lint/]);
    await checkPage(page, `workspace-pr-${scheme}`);
    await shoot(page, "workspace-pr", scheme, who);
  }
  if (who === "desktop") {
    // c. beside the session (1280 px wide: fixed, no toggle)
    await page.goto(`/app/workspace/s/${p.run}`);
    const side = page.getByRole("region", { name: "Worktree panel" });
    await expect(side.getByRole("list", { name: "Changed files" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Worktree", exact: true })).toHaveCount(0);
    await checkPage(page, "workspace-session-panel");
    await shoot(page, "workspace-session-panel", "light", who);
  }
});

// workspace Task 9: file:line links land on the file view. Ways it can
// fail, written first: a link that goes nowhere (spec failure mode 3), the
// line not marked or not in view, a phone page widened by a long line, and
// a diff line number that does not open its line.

test("a file:line link opens the file at its line", async ({ page, request }, info) => {
  const who = info.project.name;
  const t = await talks(request, who);
  await page.goto(`/app/workspace/s/${t.run}`);
  const recap = transcript(page).locator("[data-kind='assistant']").filter({ hasText: "Line 1 of the recap." });
  await recap.scrollIntoViewIfNeeded();
  await recap.getByRole("link", { name: "src/app.py:12" }).click();
  await expect(page).toHaveURL(new RegExp(`/app/workspace/w/${t.task}\\?file=src%2Fapp\\.py&line=12$`));
  const code = page.getByLabel("src/app.py", { exact: true });
  const current = code.locator("[aria-current='true']");
  await expect(current).toHaveAttribute("data-line", "12");
  await expect(current).toContainText("line 12");
  await expect(current).toBeInViewport();
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await checkPage(page, `workspace-file-${scheme}`);
    await shoot(page, "workspace-file", scheme, who);
  }
  await page.getByRole("button", { name: "Back to the worktree" }).click();
  await expect(page.getByRole("tablist", { name: "Worktree" })).toBeVisible();

  // a diff's line number opens that line (the panel world's changed file)
  const p = await panels(request, who);
  await page.goto(`/app/workspace/w/${p.task}?diff=src%2Fapp.py`);
  await page.getByRole("link", { name: "Line 1 of src/app.py" }).click();
  await expect(page.getByLabel("src/app.py", { exact: true }).locator("[aria-current='true']")).toContainText("x = 3");
});

// workspace Task 10 (spec §5, Look refresh): phone polish. Ways it can fail,
// written first: Back losing the list's scroll position; the worktree more
// than one tap from a session; the header or composer under the notch or
// the home indicator; sideways scroll or an axe failure on any of it.

test("on a phone: Back keeps the list's place, one tap to the worktree", async ({ page, request }, info) => {
  test.skip(info.project.name !== "phone", "phone only");
  const s = await ids(request, "phone");
  const p = await panels(request, "phone");
  await page.goto("/app/workspace");
  await expect(tree(page)).toBeVisible();
  // scroll the list, open a session, come Back: the same place
  await page.evaluate(() => window.scrollTo(0, 300));
  // 053: the row on screen first (the click would scroll to it, so the place
  // Back returns to depended on where the other worlds' rows put it)
  const row = sessionRow(page, s.idleRun);
  await row.scrollIntoViewIfNeeded();
  const y = await page.evaluate(() => window.scrollY);
  expect(y, "the list is scrolled").toBeGreaterThan(0);
  await row.click();
  await expect(page).toHaveURL(/\/app\/workspace\/s\//);
  await page.getByRole("link", { name: "Back to Workspace" }).click();
  await expect(tree(page)).toBeVisible();
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(y);
  // the Transcript | Worktree switch
  await page.goto(`/app/workspace/s/${p.run}`);
  const view = page.getByRole("tablist", { name: "Session view" });
  await view.getByRole("tab", { name: "Worktree" }).click();
  await expect(page).toHaveURL(/\?view=worktree$/);
  await expect(page.getByRole("list", { name: "Changed files" })).toBeVisible();
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await checkPage(page, `workspace-phone-worktree-${scheme}`);
    await shoot(page, "workspace-phone-worktree", scheme, "phone");
  }
  await page.goBack();
  await expect(page.getByRole("log", { name: "Transcript" })).toBeVisible();
  // safe areas: the header and the composer pad by the insets
  const pads = await page.evaluate(() => ({
    head: getComputedStyle(document.querySelector(".ws-session-head")!).paddingTop,
    composer: getComputedStyle(document.querySelector(".ws-composer")!).paddingBottom,
  }));
  expect(pads.head).not.toBe("");
  expect(pads.composer).not.toBe("");
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await checkPage(page, `workspace-phone-session-${scheme}`);
    await shoot(page, "workspace-phone-session", scheme, "phone");
  }
});

// workspace Task 10 review fix: on a phone, Worktree and back keeps the
// transcript where the operator was reading (failure mode 5), and the reset
// a hidden box gets never loads an older page.
test("on a phone: Worktree and back keeps the transcript's place", async ({ page, request }, info) => {
  test.skip(info.project.name !== "phone", "phone only");
  const t = await talks(request, "phone");
  await page.goto(`/app/workspace/s/${t.longRun}`);
  await expect(transcript(page).getByText("Entry 2000", { exact: true })).toBeVisible();
  const box = transcript(page);
  await box.evaluate((el) => el.scrollBy(0, -1500));
  await page.waitForTimeout(300);
  const before = await box.evaluate((el) => el.scrollTop);
  expect(before).toBeGreaterThan(400); // above the older-page threshold, below the top
  // the first row in view, by key, and how far it sits from the box's top
  const firstInView = () =>
    box.evaluate((el) => {
      const top = el.getBoundingClientRect().top;
      const rows = [...el.querySelectorAll<HTMLElement>("[data-key]")]
        .map((r) => ({ key: r.dataset.key!, rect: r.getBoundingClientRect() }))
        .filter((r) => r.rect.bottom > top)
        .sort((a, b) => a.rect.top - b.rect.top);
      return { key: rows[0]!.key, offset: Math.round(rows[0]!.rect.top - top) };
    });
  const seen = await firstInView();
  const pages: string[] = [];
  page.on("request", (r) => {
    if (r.url().includes(`/api/runs/${t.longRun}/transcript?`)) pages.push(r.url());
  });
  const view = page.getByRole("tablist", { name: "Session view" });
  await view.getByRole("tab", { name: "Worktree" }).click();
  await expect(page.getByRole("tablist", { name: "Worktree" })).toBeVisible();
  await view.getByRole("tab", { name: "Transcript" }).click();
  await expect(box).toBeVisible();
  await page.waitForTimeout(500);
  expect(Math.abs((await box.evaluate((el) => el.scrollTop)) - before)).toBeLessThan(4);
  // review fix: the same messages, not only the same offset (row sizes kept
  // while hidden: virtual-core would cache the 0s display: none reports)
  const again = await firstInView();
  expect(again.key).toBe(seen.key);
  expect(Math.abs(again.offset - seen.offset)).toBeLessThan(4);
  expect(pages).toEqual([]); // no older page, no refetch
});

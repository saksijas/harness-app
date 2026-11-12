import type { Locator, Page } from "@playwright/test";

// gate: Home is a board of task cards since Pair Task 17 (Needs you, Working,
// Done; Idle behind "Show idle"). The older flows (m2b, m4, m4l, m4b, m4r,
// m5, p2b, p2c, p5a) read Home through these, not through the P2e Task 5
// sections (Needs you rows, Moving, Ready) that the board replaced.

export type Column = "Needs you" | "Working" | "Done" | "Idle";

export function column(page: Page, name: Column): Locator {
  return page.getByRole("region", { name, exact: true });
}

/** The card of the task titled `title` (a substring) in `name`. */
export function card(page: Page, name: Column, title: string | RegExp): Locator {
  return column(page, name).locator("li[data-task] > article.task-card").filter({
    has: page.locator(".card-title", { hasText: title }),
  });
}

/** What a column lists: its cards' titles, then any row of no task (an
 * intake issue, a finished stack review) under Needs you. */
export async function titles(page: Page, name: Column): Promise<string[]> {
  return column(page, name).locator(".card-title, .inbox-title, .action-title").allInnerTexts();
}

/** The card's primary action (a link or a button). */
export function primary(c: Locator): Locator {
  return c.locator(".card-actions .button-primary");
}

/** Open a place from the Main nav. Tasks, Workspace (Sessions), Issues and
 * Worktrees are tabs inside Runs; Home is the Inbox tab and Feed the Activity
 * tab (086 T4); on a phone Chat, Jam and Settings sit behind More. */
export async function goTo(
  page: Page,
  name: "Home" | "Feed" | "Chat" | "Tasks" | "Workspace" | "Issues" | "Worktrees" | "Jam" | "Settings",
) {
  const nav = page.getByRole("navigation", { name: "Main" });
  // 086 T4: the nav's words are Inbox, Runs and Activity
  const place = name === "Feed" ? "Activity" : name === "Home" ? "Inbox" : ["Tasks", "Workspace", "Issues", "Worktrees"].includes(name) ? "Runs" : name;
  const link = nav.getByRole("link", { name: new RegExp(`^${place}`) });
  if ((await link.count()) > 0) {
    await link.click();
  } else {
    await nav.getByRole("button", { name: /^More/ }).click();
    await page.getByRole("dialog", { name: "More" }).getByRole("link", { name: new RegExp(`^${place}`) }).click();
  }
  if (place === "Runs") {
    const tab = name === "Workspace" ? "Sessions" : name;
    await page.getByRole("navigation", { name: "Runs sections" }).getByRole("link", { name: tab, exact: true }).click();
  }
}

/** The board's Approve opens the plan itself; the plan gate's question page
 * still exists (Telegram and Chat link it): open it by the gate's id. */
export async function openGateQuestion(page: Page) {
  const inbox = (await (await page.request.get("/api/inbox")).json()) as {
    questions: { id: string; kind: string; workflow_id?: string | null; body?: { gate?: string } }[];
  };
  const gate = inbox.questions.find((q) => q.kind === "approval" && q.body?.gate === "plan");
  if (!gate) throw new Error("no open plan gate question");
  await page.goto(`/app/questions/${gate.id}`);
}

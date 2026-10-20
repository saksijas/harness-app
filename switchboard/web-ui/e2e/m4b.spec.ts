import { existsSync } from "node:fs";
import { type APIRequestContext, type Page, chromium, expect, test } from "@playwright/test";

// M4b Task 20: a stack review from the dashboard. Paste three PR links in
// the wrong order -> the refusal suggests the order -> Review -> the review
// page fills live as each reviewer finishes (one finding on #12) -> export
// -> #12 moves on GitHub -> Check now -> stale -> Rerun (refused until the
// top PR is restacked) -> snapshot 2 runs, History lists snapshot 1 as
// stale. Phone width (390 px) throughout, against the real daemon, stack
// review engine and API (tests/e2e/m4b_server.py on the M4b E2E harness).
// Fakes only at the edges: the reviewers (/_test/agent/*), gh (read-only),
// the GitHub remote (/_test/push, /_test/restack), the clock. #12's title
// and the finding's text carry HTML on purpose: they must stay text. Every
// page is checked for horizontal overflow and injected elements. Facts go
// to tests/e2e/artifacts/m4b_browser.e2e.json through the server;
// screenshots and the trace stay in test-results/m4b/ (never compared).
// The flow waits on visible state only, never on sleeps.

type Step = { step: string } & Record<string, unknown>;

const NO_CHROMIUM = "Chromium is not installed: run `pnpm exec playwright install chromium`";
if (!existsSync(chromium.executablePath())) {
  if (process.env.CI) throw new Error(`${NO_CHROMIUM} (required when CI is set)`);
  test.skip(true, NO_CHROMIUM);
}

const SHOTS = "test-results/m4b";
const prUrl = (n: number) => `https://github.com/octo/app/pull/${n}`;

// Agent text carrying HTML: an `onerror` or a script that ran would set
// window.sbPwned. (#12's title, set by the server, carries the same.)
const IMG = (who: string) => `<img src=x onerror="window.sbPwned='${who}'">`;
const SCRIPT = (who: string) => `<script>window.sbPwned='${who}'</script>`;
const FINDING = `One lock serialises every queue ${IMG("finding")} ${SCRIPT("finding")}`;
const EVIDENCE = `core/lock.py:3 the lock is module-wide ${IMG("evidence")}`;

async function control(request: APIRequestContext, path: string, data?: unknown) {
  const response =
    data === undefined ? await request.get(path) : await request.post(path, { data });
  expect(response.ok(), `${path}: ${response.status()} ${await response.text()}`).toBeTruthy();
  return response.json();
}

/** The page's horizontal overflow in px (0 when it fits the phone). */
const overflow = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

/** Elements the dashboard never renders itself: any of them came from a
 * PR title or agent text. And whether an injected handler ran. */
const injected = (page: Page) =>
  page.evaluate(() => ({
    img: document.querySelectorAll("#root img").length,
    script: document.querySelectorAll("#root script").length,
    iframe: document.querySelectorAll("#root iframe").length,
    ran: (window as unknown as { sbPwned?: string }).sbPwned ?? null,
  }));

const CLEAN = { img: 0, script: 0, iframe: 0, ran: null };

/** Overflow and injection checks for the page on screen, by name. */
async function checkPage(page: Page, name: string, checks: Record<string, unknown>) {
  const px = await overflow(page);
  expect(px, `${name} is wider than the phone`).toBeLessThanOrEqual(0);
  const found = await injected(page);
  expect(found, `${name} rendered PR or agent HTML`).toEqual(CLEAN);
  checks[name] = { overflow_px: px, injected: found };
}

/** A full-page screenshot from the top. Kept, never compared. */
async function shot(page: Page, name: string) {
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true });
}

/** A line without its relative times ("taken 3h ago", " · 5s ago"). */
const noAgo = (text: string) =>
  text
    .replace(/\b\d+[smhd] ago\b/g, "<ago>")
    // repolish C33 fix round 1: Task 7's relativeTime ("just now", "5 min ago",
    // "3 h ago", then a weekday or "Oct 5") as the line's last part; the world's
    // clock is fixed but the browser's is the wall clock
    // repolish final fix (C-m2): the history row's time may be followed by " (shown)"
    .replace(/ · (?:just now|\d+ (?:min|h) ago|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)|[A-Z][a-z]{2} \d{1,2})( \(shown\))?$/, " · <ago>$1")
    // repolish final fix (C-m2): the stack page's "taken …" / "checked …" use relativeTime too
    .replace(/\b(taken|checked) (?:just now|\d+ (?:min|h) ago|(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)|[A-Z][a-z]{2} \d{1,2}|\d{1,2} [A-Z][a-z]{2})/g, "$1 <ago>");
// end repolish C33 fix round 1

const lines = (text: string) => text.split("\n").map(noAgo).filter(Boolean);

test("M4b: request a stack review -> results -> export -> stale -> rerun", async ({ page }) => {
  const steps: Step[] = [];
  const pages: Record<string, unknown> = {};
  const dialogs: string[] = [];
  page.on("dialog", (d) => {
    dialogs.push(d.message());
    void d.accept();
  });

  // 1. New task -> Review stack; the links pasted in the wrong order are
  //    refused with the reason and the suggested order, which only rewrites
  //    the links.
  await page.goto("/app/tasks/new");
  await page.getByRole("radio", { name: "Review a stack" }).check(); // P2e Task 5: a segmented choice
  const links = page.getByLabel("Pull request links, bottom of the stack first");
  await links.fill([prUrl(12), prUrl(11), prUrl(13)].join("\n"));
  const order = page.getByLabel("Order");
  await expect(order).toHaveText("#12 → #11 → #13");
  const review = page.getByRole("button", { name: "Review", exact: true });
  await review.click();
  const refusal = page.getByRole("alert");
  const use = refusal.getByRole("button", { name: "Use #11, #12, #13" });
  await expect(use).toBeVisible();
  await expect(refusal.getByText(/^Fix: /)).toBeVisible();
  await checkPage(page, "request refused", pages);
  const refused = lines(await refusal.innerText());
  await use.click();
  await expect(order).toHaveText("#11 → #12 → #13");
  await expect(page.getByRole("alert")).toHaveCount(0);
  await expect(page).toHaveURL(/\/app\/tasks\/new$/);
  await checkPage(page, "request reordered", pages);
  await shot(page, "m4b-request");
  steps.push({
    step: "1 the wrong order is refused; the suggestion rewrites the links",
    refusal: refused,
    links: (await links.inputValue()).split("\n"),
    order: await order.innerText(),
  });

  // 2. Review -> the stack review page; PR #11's reviewer is running.
  await review.click();
  await expect(page).toHaveURL(/\/app\/stack-reviews\/sr_[0-9a-f]{12}$/);
  const reviewUrl = new URL(page.url()).pathname;
  const head = page.getByRole("region", { name: "Stack review" });
  const card = (n: number) => page.getByRole("article", { name: `PR #${n}` });
  const whole = page.getByRole("article", { name: "Whole stack" });
  await expect(card(11).getByText("reviewing", { exact: true })).toBeVisible();
  await expect(head.getByRole("link", { name: "#13" })).toBeVisible();
  await checkPage(page, "review started", pages);
  steps.push({
    step: "2 Review starts the review; PR #11 is reviewing",
    url: reviewUrl,
    header: lines(await head.innerText()),
    chips: await head.getByRole("link", { name: /^#\d+$/ }).evaluateAll((as) =>
      as.map((a) => [a.textContent, a.getAttribute("href")]),
    ),
    badges: await page.locator("article.stack-pr header .badge").allInnerTexts(),
  });

  // 3. Each reviewer hands in its verdict; the cards fill live (no reload).
  const handed: unknown[] = [];
  for (const n of [11, 12, 13]) {
    const packets = n === 12 ? [{ summary_plain: FINDING, evidence: EVIDENCE }] : [];
    const summary = n === 12 ? "The lock is shared by every queue." : `PR #${n} is fine.`;
    handed.push(await control(page.request, "/_test/agent/verdict", { packets, summary }));
    handed.push(await control(page.request, "/_test/agent/finish", {}));
    await expect(card(n).getByText("reviewed", { exact: true })).toBeVisible();
  }
  await expect(whole.getByText("reviewing", { exact: true })).toBeVisible();
  handed.push(
    await control(page.request, "/_test/agent/verdict", { summary: "The stack fits together." }),
  );
  handed.push(await control(page.request, "/_test/agent/finish", {}));
  await expect(page.getByText("Review complete.")).toBeVisible();
  await expect(card(12).getByText("Changes suggested: 1 important")).toBeVisible();
  for (const n of [11, 13]) await expect(card(n).getByText("No blocking findings")).toBeVisible();
  await expect(whole.getByText("No blocking findings")).toBeVisible();
  await expect(head.getByText("current", { exact: true })).toBeVisible();
  // The hostile title and finding are their literal text.
  const title12 = await card(12).locator("> p.plain").first().innerText();
  const finding = card(12).locator(".stack-finding");
  await finding.getByText("Details").click();
  await checkPage(page, "results", pages);
  await shot(page, "m4b-results");
  steps.push({
    step: "3 the reviewers finish; the cards fill live, one finding on #12",
    agents: handed,
    title_12_is_text: title12.includes("<img src=x onerror="),
    finding: lines(await finding.innerText()),
    finding_links: await finding.locator("a").evaluateAll((as) => as.map((a) => a.getAttribute("href"))),
    verdicts: await page.locator("article.stack-pr > p strong").allInnerTexts(),
    badges: await page.locator("article.stack-pr header .badge").allInnerTexts(),
    header: lines(await head.innerText()),
  });

  // 4. Export -> the sheet holds the Markdown; Copy. The inbox lists the
  //    review under "Ready to review".
  await head.getByRole("button", { name: "Export" }).click();
  const exported = page.getByRole("textbox", { name: "Exported Markdown" });
  await expect(exported).toHaveValue(/^## Switchboard stack review: `octo\/app` \[#11\]/);
  await page.getByRole("button", { name: "Copy" }).click();
  await expect(page.getByText("Copied.")).toBeVisible();
  await checkPage(page, "export", pages);
  const exportText = await exported.inputValue();
  await head.getByRole("button", { name: "Export" }).click();
  // repolish Task 15: the one Inbox list; the review is a row under "Ready to review"
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: /^Home/ }) /* P2e Task 5: the Inbox is Home */.click();
  // gate: a stack review has no task, so the board lists it under Needs you's "Not on a task"
  const reviewRow = page
    .getByRole("region", { name: "Not on a task" })
    .getByRole("listitem")
    .filter({ hasText: "octo/app #11, #12, #13" });
  const ready = reviewRow.getByRole("link", { name: "Stack review finished" });
  await expect(ready).toBeVisible();
  // end repolish Task 15
  await checkPage(page, "inbox", pages);
  const readyText = await ready.innerText();
  // fix round 1: the row's detail names the PRs, the findings and a stale state
  const readyDetail = noAgo(await reviewRow.locator(".inbox-detail").innerText());
  await ready.click();
  await expect(page).toHaveURL(new RegExp(`${reviewUrl}$`));
  await expect(page.getByText("Review complete.")).toBeVisible();
  steps.push({
    step: "4 Export shows the Markdown and copies it; the inbox lists the review",
    export: exportText.split("\n"),
    has_stale_block: exportText.includes("**Stale:**"),
    inbox: readyText,
    inbox_detail: readyDetail, // repolish Task 15 fix round 1
  });

  // 5. #12 moves on GitHub; a minute later Check now asks GitHub once per
  //    PR and the review is stale.
  const gh0 = await control(page.request, "/_test/gh");
  const pushed = await control(page.request, "/_test/push", { number: 12 });
  await control(page.request, "/_test/clock", { seconds: 61 });
  const checkNow = head.getByRole("button", { name: "Check now" });
  await checkNow.click();
  await expect(head.getByText("stale: #12 changed")).toBeVisible();
  // Spaced: a second tap is not possible for 10 s.
  await expect(checkNow).toBeDisabled();
  const banner = page.getByRole("status", { name: "Stale review" });
  await expect(banner).toContainText("PR #12 changed after this review. Findings may no longer apply.");
  const gh1 = await control(page.request, "/_test/gh");
  await head.getByRole("button", { name: "Export" }).click();
  await expect(exported).toHaveValue(/\*\*Stale:\*\* PR #12 head/);
  const staleExport = await exported.inputValue();
  await head.getByRole("button", { name: "Export" }).click();
  await checkPage(page, "stale", pages);
  await shot(page, "m4b-stale");
  steps.push({
    step: "5 #12 moves; Check now marks the review stale",
    pushed,
    pr_view_calls_for_check: gh1.pr_view - gh0.pr_view,
    check_now_disabled: await checkNow.isDisabled(),
    header: lines(await head.innerText()),
    banner: lines(await banner.innerText()),
    export_stale: staleExport.split("\n").filter((l) => l.startsWith("> ")),
  });

  // 6. Rerun (confirmed) is refused while #13 is not restacked on #12's
  //    new head; once it is, Rerun takes snapshot 2 and History keeps
  //    snapshot 1 as stale.
  const rerun = head.getByRole("button", { name: "Rerun" });
  await rerun.click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Review again" }).click(); // P2e Task 2: the confirm is a dialog now
  const rerunRefusal = head.getByRole("alert");
  await expect(rerunRefusal).toBeVisible();
  await expect(head.getByText(/^Snapshot 1 · /)).toBeVisible();
  await checkPage(page, "rerun refused", pages);
  const rerunRefused = lines(await rerunRefusal.innerText());
  const restacked = await control(page.request, "/_test/restack", { number: 13 });
  await rerun.click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Review again" }).click(); // P2e Task 2
  await expect(head.getByText(/^Snapshot 2 · /)).toBeVisible();
  await expect(card(11).getByText("reviewing", { exact: true })).toBeVisible();
  await expect(head.getByText("running", { exact: true })).toHaveCount(0);
  const history = page.getByRole("region", { name: "History" });
  await expect(history.getByRole("listitem")).toHaveCount(2);
  await expect(history.getByRole("link", { name: /^Snapshot 1 · completed · stale · 1 finding/ })).toBeVisible();
  await expect(page.getByRole("status", { name: "Stale review" })).toHaveCount(0);
  await checkPage(page, "snapshot 2 running", pages);
  steps.push({
    step: "6 Rerun is refused until #13 is restacked, then snapshot 2 runs",
    refused: rerunRefused,
    restacked,
    header: lines(await head.innerText()),
    progress: lines(await page.getByRole("region", { name: "Progress" }).innerText()),
    badges: await page.locator("article.stack-pr header .badge").allInnerTexts(),
    history: (await history.getByRole("listitem").allInnerTexts()).map(noAgo),
  });

  // 7. Snapshot 1 is still readable from History.
  await history.getByRole("link", { name: /^Snapshot 1 · / }).click();
  await expect(page).toHaveURL(/\?snapshot=ss_[0-9a-f]{12}$/);
  await expect(page.getByText("This is an older snapshot.")).toBeVisible();
  await expect(card(12).getByText("Changes suggested: 1 important")).toBeVisible();
  await checkPage(page, "snapshot 1 from history", pages);
  steps.push({
    step: "7 snapshot 1 stays readable from History",
    header: lines(await head.innerText()),
    verdicts: await page.locator("article.stack-pr > p strong").allInnerTexts(),
  });

  // The review is read-only: gh refused nothing because nothing was asked.
  const gh = await control(page.request, "/_test/gh");
  expect(gh.forbidden, "a gh write was attempted").toEqual([]);
  steps.push({ step: "8 every page fits the phone and kept PR and agent HTML as text", pages, dialogs });
  const result = await control(page.request, "/_test/finish", { steps });
  const facts = JSON.parse(result.rendered).at(-1);
  expect(facts.forbidden_gh_calls).toEqual([]);
  expect(facts.remote_refs_unchanged).toBe(true);
  expect(
    result.match,
    `artifact differs; rerun with SWITCHBOARD_UPDATE_ARTIFACTS=1:\n${result.rendered}`,
  ).toBe(true);
});

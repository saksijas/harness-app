import { expect, test, type Page } from "@playwright/test";
import { checkPage, needChromium, shoot } from "./look";

// 090 Task 7: the My PRs page at phone and desktop width, dark and light. The
// daemon serves the app; /api/my-prs and /api/my-prs/people are answered here
// (the page's reads are a snapshot, so a fixture is the whole story), and the
// Run and Ping posts are recorded.
//
// Ways it can fail, written first:
// 1. buckets out of order or an empty one drawn;
// 2. Run on a PR outside Changes requested, or Ping outside Review needed;
// 3. the Ping sheet opens with nobody picked for a mapped reviewer;
// 4. a disabled Ping with no reason on the page;
// 5. sideways scroll or an axe failure, light or dark, phone or desktop.

needChromium();

const NOW = Date.now();
const ago = (min: number) => new Date(NOW - min * 60_000).toISOString();
const pr = (n: number, over: Record<string, unknown>) => ({
  number: n,
  title: `PR ${n}`,
  url: `https://github.com/octo/app/pull/${n}`,
  draft: false,
  head: `feat-${n}`,
  base: "main",
  head_sha: "abc1234",
  bucket: "review_needed",
  kind: "code",
  review: "review_needed",
  ci: "green",
  merge: "mergeable",
  requested: [],
  changes_by: [],
  changes_at: null,
  task_id: null,
  task_status: null,
  rerequest: null,
  pings: [],
  ...over,
});
const ROWS = [
  pr(5143, {
    title: "P1.2: typed dollar columns and a one-time fill",
    bucket: "changes_requested",
    review: "changes_requested",
    ci: "failing",
    merge: "conflicts",
    changes_by: ["ana"],
  }),
  pr(5140, {
    title: "Lender portal: the eligibility rules, with a title long enough to wrap on a phone",
    bucket: "changes_requested",
    review: "changes_requested",
    task_id: "t_abc123",
    task_status: "active", // 090 final fix: a working composed task's status
  }),
  pr(5150, {
    title: "Spec: the quote service",
    kind: "spec",
    requested: ["ana", "bo"],
    pings: [{ slack_user_id: "U1", name: "Ana", at: ago(130), ok: true }],
    merge: "stacked:#5143",
  }),
  pr(5151, { title: "Fix the rounding in the sizer", requested: ["bo"], ci: "running" }),
  pr(5120, { title: "Docs: the onboarding guide", bucket: "approved", review: "approved", kind: "docs", merge: "behind" }),
  pr(5160, { title: "Rename the loan table", bucket: "no_review", review: "none", ci: "not_run" }),
  pr(5170, { title: "WIP: the new ledger", bucket: "draft", draft: true, review: "none", ci: "not_run" }),
];
const TALLY = { changes_requested: 2, review_needed: 2, approved: 1, no_review: 1, draft: 1 };
const PEOPLE: Record<string, unknown> = {
  people: [
    { id: "U1", name: "ana", display: "Ana Li", first_name: "Ana", email: "ana@example.com" },
    { id: "U2", name: "bo", display: "Bo Kim", first_name: "Bo", email: "bo@example.com" },
  ],
  scopes: { ok: true, missing: [] },
  mapped: { ana: "U1" },
  as_of: ago(5),
  refreshing: false,
  refresh_error: null,
};

async function serve(page: Page, people: Record<string, unknown> = PEOPLE) {
  await page.route("**/api/my-prs", (r) =>
    r.fulfill({ json: { repo: "octo/app", rows: ROWS, as_of: ago(3), refreshing: false, refresh_error: null, tally: TALLY } }),
  );
  await page.route("**/api/my-prs/people", (r) => r.fulfill({ json: people }));
}

test("My PRs: buckets, chips, actions", async ({ page }, info) => {
  const who = info.project.name;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await serve(page);
    await page.goto("/app/my-prs");
    await expect(page.getByRole("heading", { level: 1, name: "My PRs" })).toBeVisible();
    // 1. the buckets, in order, none empty
    await expect(page.locator("main h2")).toHaveText([
      /^Changes requested 2$/,
      /^Review needed 2$/,
      /^Approved 1$/,
      /^No review yet 1$/,
      /^Draft 1$/,
    ]);
    // 2. Run only on Changes requested, Ping only on Review needed
    // (#5140 has an agent running, so only #5143 offers Run)
    await expect(page.getByRole("button", { name: "Run" })).toHaveCount(1);
    await expect(page.getByRole("button", { name: "Ping" })).toHaveCount(2);
    await expect(page.getByRole("article", { name: "PR #5120" }).getByRole("button")).toHaveCount(0);
    await expect(page.getByText("Pinged Ana 2 h ago")).toBeVisible();
    await expect(page.getByRole("link", { name: /t_abc123/ })).toBeVisible();
    await checkPage(page, `my-prs-${scheme}`);
    await shoot(page, "my-prs", scheme, who);

    // 3. the Ping sheet: the mapped reviewer is picked, the unmapped one is asked
    await page.getByRole("article", { name: "PR #5150" }).getByRole("button", { name: "Ping" }).click();
    const sheet = page.getByRole("dialog", { name: "Ping about #5150" });
    await expect(sheet.getByRole("checkbox", { name: /Ana Li/ })).toBeChecked();
    await expect(sheet.getByLabel("Slack person for bo")).toBeVisible();
    await page.waitForTimeout(400); // the sheet's slide
    await shoot(page, "my-prs-ping", scheme, who, { fullPage: false });
    await page.keyboard.press("Escape");
    await expect(sheet).toHaveCount(0);
  }
});

test("My PRs: Ping off and the off state", async ({ page }, info) => {
  const who = info.project.name;
  for (const scheme of ["dark", "light"] as const) {
    await page.emulateMedia({ colorScheme: scheme });
    await serve(page, { ...PEOPLE, scopes: { ok: false, missing: ["im:write"] } });
    await page.goto("/app/my-prs");
    // 4. disabled with its reason
    await expect(page.getByRole("button", { name: "Ping" }).first()).toBeDisabled();
    await expect(page.getByText("Ping is off. Slack token lacks im:write: add it to the user token and reinstall.")).toBeVisible();
    await checkPage(page, `my-prs-ping-off-${scheme}`);
    await shoot(page, "my-prs-ping-off", scheme, who);

    await page.unroute("**/api/my-prs");
    await page.route("**/api/my-prs", (r) => r.fulfill({ status: 404, json: { detail: "My PRs is off: set my_prs.repo" } }));
    await page.goto("/app/my-prs");
    await expect(page.getByText("My PRs is off")).toBeVisible();
    await checkPage(page, `my-prs-off-${scheme}`);
    await shoot(page, "my-prs-off", scheme, who);
    await page.unroute("**/api/my-prs");
    await page.unroute("**/api/my-prs/people");
  }
});

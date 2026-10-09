/*
 * Settings is a read-only overview: who is looking (Tailscale login), run
 * capacity per account, configured repositories and the app version.
 *
 * Failure modes:
 * 1. An account whose cooldown has passed is still shown as "cooling down";
 *    one that needs a re-login is shown as ready.
 * 2. Something the API returns but the browser should never show (a config
 *    path, a token) is rendered because the page dumps whole objects.
 * 3. One failing endpoint blanks the whole page instead of only its section.
 * 4. The page offers actions (sign-out, push) that this deployment does not
 *    have (user decisions: Tailscale only, no Web Push). M3c: the only
 *    actions are Check now (per account) and Add repo; enable, disable and
 *    login stay CLI-only.
 *
 * M3c Task 12 (account health):
 * 5. An account payload from before M3c (no `status`) no longer renders, or
 *    loses the old labels.
 * 6. A `fix:` line is shown for a ready account, or a fix with a
 *    `fix_warning` (a cooldown's clear-cooldown override) is presented as a
 *    plain fix.
 * 7. Check now stays clickable while it runs (double probes), or a failed
 *    check blanks the page instead of showing the server's message.
 * 8. A check that is still running (`checking: true`) is never refreshed,
 *    so its result never shows.
 *
 * Task 12 review:
 * 9. At phone width the accounts table is restyled as cards (`display:
 *    block`), which drops its table semantics: screen readers lose the
 *    rows, headers and cells unless the roles are explicit.
 * 10. Every Check now button has the same accessible name, so a screen
 *     reader cannot tell which account it checks.
 * 11. A check that never finishes on the server is polled every few seconds
 *     forever; or polling stops but the row stays disabled for good.
 * 12. Checking account B clears A's "checking…" (A can be clicked again:
 *     double probe) or replaces A's error.
 *
 * Settings cards fit (desktop, ~2000 px; the operator's first local run):
 * 13. "Check now" breaks mid-word ("Chec / k now"): the cell's
 *     `overflow-wrap: anywhere` reaches the button, which has no nowrap.
 * 14. An alias breaks mid-word ("claude- / b") for the same reason.
 * 15. The fix command sits inside the narrow State cell and, with
 *     `overflow-wrap: anywhere` on every cell, wraps letter by letter down a
 *     column a few characters wide. It must be its own full-width line under
 *     the row (one cell spanning every column), the command in code style
 *     (only the code may wrap anywhere), with a copy button that copies the
 *     command alone (never the "fix:" label).
 * 16. A cooldown's override and its warning lose their labels when moved.
 * 17. A table too wide for its card widens the page instead of scrolling
 *     inside the card (390 px phone included).
 *
 * repolish Task 21: Settings is six pages; the tests below render the moved
 * cards together, SettingsLayout.test.tsx checks which page holds which.
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { AccountsCard } from "./Settings";
// repolish Task 21: Settings is six pages; these tests drive the moved cards
// together, as the one page they used to share. SettingsLayout.test.tsx
// checks that each card is on exactly one page.
import { Advanced } from "./settings/Advanced";
import { Connections } from "./settings/Connections";
import { General } from "./settings/General";
import { Permissions } from "./settings/Permissions";
import { Repositories } from "./settings/Repositories";

function Settings({ checkPollMs }: { checkPollMs?: number } = {}) {
  return (
    <>
      <General />
      <Connections />
      <Repositories />
      <Advanced />
      <Permissions />
      <AccountsCard checkPollMs={checkPollMs} />
    </>
  );
}
// end repolish Task 21

const HOUR = 3_600_000;

function accounts() {
  return {
    max_concurrent_runs: 3,
    active_runs: 1,
    accounts: [
      { alias: "claude-a", provider: "claude", max_runs: 1, cooldown_until: null,
        usable: true, active_runs: 1, config_dir: "/home/me/.claude-a" },
      { alias: "claude-b", provider: "claude", max_runs: 1, cooldown_until: null,
        usable: false, active_runs: 0 },
      { alias: "claude-c", provider: "claude", max_runs: 2,
        cooldown_until: new Date(Date.now() + HOUR).toISOString(), usable: true,
        active_runs: 0 },
      { alias: "codex-a", provider: "codex", max_runs: 1,
        cooldown_until: new Date(Date.now() - HOUR).toISOString(), usable: true,
        active_runs: 0 },
    ],
  };
}

function row(alias: string): HTMLElement {
  const cell = screen.getByRole("cell", { name: alias });
  const tr = cell.closest("tr");
  if (!tr) throw new Error(`no row for ${alias}`);
  return tr;
}

/** The full-width fix line under an account's row (Settings cards fit). */
function fixRow(alias: string): HTMLElement {
  const next = row(alias).nextElementSibling;
  if (!(next instanceof HTMLElement) || !next.classList.contains("fix-row")) {
    throw new Error(`no fix line under ${alias}`);
  }
  return next;
}

function hasFixRow(alias: string): boolean {
  return row(alias).nextElementSibling?.classList.contains("fix-row") ?? false;
}

test("shows the login, capacity, account states, repositories and version", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json(accounts()),
    "GET /api/repos": () =>
      json([
        { alias: "app", default_branch: "main" },
        { alias: "docs", default_branch: "trunk" },
      ]),
  });
  renderPage(<Settings />, { path: "/settings", route: "/settings" });
  expect(await screen.findByText(/Signed in through Tailscale as me@example.com/)).toBeInTheDocument();
  expect(await screen.findByText("1 of 3 run slots in use")).toBeInTheDocument();
  expect(within(row("claude-a")).getByText("ready")).toBeInTheDocument();
  expect(within(row("claude-a")).getByText("1/1")).toBeInTheDocument();
  expect(within(row("claude-b")).getByText("needs re-login")).toBeInTheDocument();
  expect(within(row("claude-c")).getByText(/^cooling down until /)).toBeInTheDocument();
  // The cooldown is over: the account is ready again.
  expect(within(row("codex-a")).getByText("ready")).toBeInTheDocument();
  expect(await screen.findByRole("cell", { name: "docs" })).toBeInTheDocument();
  expect(within(row("docs")).getByText("trunk")).toBeInTheDocument();
  expect(screen.getByText(/^Switchboard \d+\.\d+\.\d+/)).toBeInTheDocument();
});

test("never shows config paths and offers no sign-out or push", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json(accounts()),
    "GET /api/repos": () => json([]),
  });
  const { container } = renderPage(<Settings />, { path: "/settings", route: "/settings" });
  await screen.findByText("1 of 3 run slots in use");
  expect(container.textContent).not.toContain("/home/me");
  expect(screen.getByText("No repositories configured.")).toBeInTheDocument();
  // M3c: the only actions are Check now per account and Add repo.
  expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([
    "Add repo",
    "Check now",
    "Check now",
    "Check now",
    "Check now",
  ]);
  // Task 12 review: each one is named after its account.
  expect(screen.getAllByRole("button").map((b) => b.getAttribute("aria-label"))).toEqual([
    null,
    "Check claude-a now",
    "Check claude-b now",
    "Check claude-c now",
    "Check codex-a now",
  ]);
  expect(container.textContent).not.toMatch(/sign out|notif|push/i);
});

test("a failing endpoint only blanks its own section", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json({ detail: "boom" }, 500),
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
  });
  renderPage(<Settings />, { path: "/settings", route: "/settings" });
  expect(await screen.findByRole("alert")).toHaveTextContent("boom");
  expect(await screen.findByRole("cell", { name: "app" })).toBeInTheDocument();
  expect(screen.getByText(/me@example.com/)).toBeInTheDocument();
});

function healthAccounts() {
  return {
    max_concurrent_runs: 3,
    active_runs: 0,
    accounts: [
      { alias: "claude-a", provider: "claude", max_runs: 1, cooldown_until: null, usable: true,
        active_runs: 0, status: "ready", fix: null, health: "ok", health_detail: "logged in",
        usage: [{ kind: "weekly", used_percent: 41, resets_at: null },
                { kind: "session", used_percent: 12, resets_at: null }],
        fingerprint: "abcd1234", config_dir: "/home/me/.claude-a" },
      { alias: "claude-b", provider: "claude", max_runs: 1, cooldown_until: null, usable: false,
        active_runs: 0, status: "needs login", fix: "switchboard account login claude-b",
        health: "auth", health_detail: "<b>not logged in</b>", usage: [] },
      // From before M3c: no status, no health.
      { alias: "claude-c", provider: "claude", max_runs: 1, cooldown_until: null, usable: false,
        active_runs: 0 },
      { alias: "codex-a", provider: "codex", max_runs: 1,
        cooldown_until: new Date(Date.now() + HOUR).toISOString(), usable: true, active_runs: 0,
        status: "cooling (weekly) until Oct 09 09:00Z", cooldown_kind: "weekly",
        fix: "switchboard account enable codex-a --clear-cooldown --config /etc/sb", health: "ok",
        fix_warning: "not needed: the account comes back by itself when the cooldown ends",
        usage: [{ kind: "weekly", used_percent: 100, resets_at: null }] },
    ],
  };
}

test("shows health status, usage and a fix line with Check now, and keeps old payloads working", async () => {
  const checked = () => ({ ...healthAccounts().accounts[1], status: "ready", fix: null,
    usable: true, health: "ok", health_detail: "logged in again" });
  let done = false;
  const calls = mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => {
      const data = healthAccounts();
      if (done) data.accounts[1] = checked() as never;
      return json(data);
    },
    "GET /api/repos": () => json([]),
    "POST /api/accounts/claude-b/check": () => {
      done = true;
      return json(checked());
    },
  });
  const { container } = renderPage(<Settings />, { path: "/settings", route: "/settings" });
  await screen.findByRole("cell", { name: "claude-a" });
  expect(within(row("claude-a")).getByText("weekly 41%, session 12%")).toBeInTheDocument();
  expect(within(row("claude-a")).getByText("ready")).toBeInTheDocument();
  expect(within(row("claude-a")).getByText("logged in")).toBeInTheDocument();
  expect(within(row("claude-b")).getByText("needs login")).toBeInTheDocument();
  expect(fixRow("claude-b")).toHaveTextContent("fix: switchboard account login claude-b");
  // Health detail is text, never markup.
  expect(within(row("claude-b")).getByText("<b>not logged in</b>")).toBeInTheDocument();
  expect(container.querySelector("td b")).toBeNull();
  expect(within(row("claude-c")).getByText("needs re-login")).toBeInTheDocument(); // M2b fallback
  // A cooldown ends by itself: the clear-cooldown command is an override, not a fix.
  expect(within(row("codex-a")).getByText("cooling (weekly) until Oct 09 09:00Z")).toBeInTheDocument();
  expect(within(fixRow("codex-a")).queryByText(/^fix:/)).toBeNull();
  expect(within(fixRow("codex-a")).getByText(/comes back by itself/)).toBeInTheDocument();
  // Fix lines (with --config) are rendered as the server sent them.
  expect(fixRow("codex-a")).toHaveTextContent(
    "override: switchboard account enable codex-a --clear-cooldown --config /etc/sb",
  );
  expect(hasFixRow("claude-a")).toBe(false); // ready: no fix line
  expect(screen.queryByText(/account login claude-a/)).toBeNull();
  expect(container.textContent).not.toContain("/home/me");
  expect(container.textContent).not.toContain("abcd1234");

  await userEvent.click(within(row("claude-b")).getByRole("button", { name: "Check claude-b now" }));
  await waitFor(() => expect(calls.some((c) => c.path === "/api/accounts/claude-b/check")).toBe(true));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
  expect(await within(row("claude-b")).findByText("logged in again")).toBeInTheDocument();
});

test("Check now is disabled while running and a server error does not blank the page", async () => {
  let release: () => void = () => {};
  const gate = new Promise<void>((r) => {
    release = r;
  });
  const calls = mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json(healthAccounts()),
    "GET /api/repos": () => json([]),
    "POST /api/accounts/claude-a/check": async () => {
      await gate;
      return json({ detail: "health checks are off in this build" }, 409);
    },
  });
  renderPage(<Settings />, { path: "/settings", route: "/settings" });
  await screen.findByRole("cell", { name: "claude-a" });
  const button = within(row("claude-a")).getByRole("button", { name: "Check claude-a now" });
  await userEvent.click(button);
  await waitFor(() => expect(button).toBeDisabled());
  expect(within(row("claude-a")).getByText("checking…")).toBeInTheDocument();
  // Other rows can still be checked.
  expect(within(row("claude-b")).getByRole("button", { name: "Check claude-b now" })).toBeEnabled();
  await userEvent.click(button);
  release();
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "claude-a: health checks are off in this build",
  );
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
  expect(screen.getByRole("cell", { name: "claude-a" })).toBeInTheDocument();
  expect(button).toBeEnabled();
});

test("a check still running on the server keeps the row checking and refreshes until done", async () => {
  let gets = 0;
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => {
      gets += 1;
      const data = healthAccounts();
      data.accounts[0] = { ...data.accounts[0]!, checking: gets < 3,
        health_detail: gets < 3 ? "logged in" : "checked again" } as never;
      return json(data);
    },
    "GET /api/repos": () => json([]),
  });
  renderPage(<Settings checkPollMs={10} />, { path: "/settings", route: "/settings" });
  await screen.findByRole("cell", { name: "claude-a" });
  expect(within(row("claude-a")).getByRole("button", { name: "Check claude-a now" })).toBeDisabled();
  expect(await within(row("claude-a")).findByText("checked again")).toBeInTheDocument();
  expect(within(row("claude-a")).getByRole("button", { name: "Check claude-a now" })).toBeEnabled();
});

test("Settings offers Add repo in the Repositories section", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json(healthAccounts()),
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/github/repos": () => json({ detail: "GitHub is not set up" }, 409),
  });
  renderPage(<Settings />, { path: "/settings", route: "/settings" });
  await userEvent.click(await screen.findByRole("button", { name: "Add repo" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("GitHub is not set up");
  expect(screen.getByRole("cell", { name: "app" })).toBeInTheDocument();
});

test("the accounts table keeps explicit table roles for its phone card layout", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json(healthAccounts()),
    "GET /api/repos": () => json([]),
  });
  renderPage(<Settings />, { path: "/settings", route: "/settings" });
  const table = await screen.findByRole("table", { name: "Accounts" });
  // Explicit, not implicit: CSS display:block on a phone drops the implicit ones.
  expect(table).toHaveAttribute("role", "table");
  const groups = table.querySelectorAll("thead, tbody");
  expect(groups).toHaveLength(1 + 4); // Settings cards fit: one row group per account
  for (const g of groups) expect(g).toHaveAttribute("role", "rowgroup");
  const rows = table.querySelectorAll("tr");
  expect(rows).toHaveLength(5 + 2); // Settings cards fit: plus the fix lines of claude-b and codex-a
  for (const r of rows) expect(r).toHaveAttribute("role", "row");
  const headers = table.querySelectorAll("th");
  expect(headers).toHaveLength(6);
  for (const h of headers) expect(h).toHaveAttribute("role", "columnheader");
  const cells = table.querySelectorAll("td");
  expect(cells).toHaveLength(4 * 6 + 2); // Settings cards fit: one full-width cell per fix line
  for (const c of cells) expect(c).toHaveAttribute("role", "cell");
  expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
    "Account", "Provider", "Runs", "State", "Usage", "Health",
  ]);
});

test("a check that never finishes is polled with backoff and given up after two minutes", async () => {
  vi.useFakeTimers();
  const start = Date.now();
  const gets: number[] = [];
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => {
      gets.push(Date.now() - start);
      const data = healthAccounts();
      data.accounts[0] = { ...data.accounts[0]!, checking: true } as never;
      return json(data);
    },
    "GET /api/repos": () => json([]),
    "POST /api/accounts/claude-a/check": () =>
      json({ ...healthAccounts().accounts[0], checking: true }),
  });
  renderPage(<Settings />, { path: "/settings", route: "/settings" });
  await vi.advanceTimersByTimeAsync(0);
  const button = () => within(row("claude-a")).getByRole("button", { name: "Check claude-a now" });
  expect(button()).toBeDisabled();
  for (let i = 0; i < 60; i++) await vi.advanceTimersByTimeAsync(10_000);
  // Starts at 3 s, doubles, never waits more than 30 s, stops at 2 minutes
  // (to the nearest 100 ms: React Query batches its updates on 0 ms timers).
  expect(gets.map((t) => Math.round(t / 100) * 100)).toEqual([0, 3_000, 6_000, 12_000, 24_000, 48_000, 78_000, 108_000, 120_000]);
  // Given up: the row can be checked again instead of staying disabled.
  expect(button()).toBeEnabled();
  expect(within(row("claude-a")).queryByText("checking…")).toBeNull();
  expect(within(row("claude-a")).getByText(/still checking on the server/)).toBeInTheDocument();
  // Checking again starts the backoff over.
  const before = gets.length;
  const clickedAt = Date.now() - start;
  fireEvent.click(button());
  await vi.advanceTimersByTimeAsync(0);
  expect(button()).toBeDisabled();
  await vi.advanceTimersByTimeAsync(3_500);
  const again = gets.slice(before).map((t) => Math.round((t - clickedAt) / 100) * 100);
  expect(again).toEqual([0, 3_000]); // the refetch after the answer, then 3 s later
});

test("Check now keeps pending state and errors per account", async () => {
  const gates: Record<string, () => void> = {};
  const gated = (alias: string, detail: string) => async () => {
    await new Promise<void>((r) => {
      gates[alias] = r;
    });
    return json({ detail }, 409);
  };
  const calls = mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json(healthAccounts()),
    "GET /api/repos": () => json([]),
    "POST /api/accounts/claude-a/check": gated("claude-a", "a is broken"),
    "POST /api/accounts/claude-b/check": gated("claude-b", "b is broken"),
  });
  renderPage(<Settings />, { path: "/settings", route: "/settings" });
  await screen.findByRole("cell", { name: "claude-a" });
  const a = within(row("claude-a")).getByRole("button", { name: "Check claude-a now" });
  const b = within(row("claude-b")).getByRole("button", { name: "Check claude-b now" });
  await userEvent.click(a);
  await userEvent.click(b);
  await waitFor(() => expect(Object.keys(gates).sort()).toEqual(["claude-a", "claude-b"]));
  // B's click leaves A checking (and not clickable again).
  expect(a).toBeDisabled();
  expect(b).toBeDisabled();
  expect(within(row("claude-a")).getByText("checking…")).toBeInTheDocument();
  expect(within(row("claude-b")).getByText("checking…")).toBeInTheDocument();
  await userEvent.click(a);
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(2);
  gates["claude-b"]!();
  expect(await screen.findByRole("alert")).toHaveTextContent("claude-b: b is broken");
  expect(b).toBeEnabled();
  expect(a).toBeDisabled();
  expect(within(row("claude-a")).getByText("checking…")).toBeInTheDocument();
  gates["claude-a"]!();
  await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(2));
  expect(screen.getAllByRole("alert").map((p) => p.textContent).sort()).toEqual([
    "claude-a: a is broken",
    "claude-b: b is broken",
  ]);
  expect(a).toBeEnabled();
  // A new check of B clears only B's error.
  await userEvent.click(b);
  await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(1));
  expect(screen.getByRole("alert")).toHaveTextContent("claude-a: a is broken");
});

// M3c github login: Settings carries the GitHub section; it never raises an
// alert of its own (the other sections' alerts stay the only ones).
test("shows the GitHub login state next to the other sections", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json(accounts()),
    "GET /api/repos": () => json([]),
    "GET /api/github": () =>
      json({
        configured: true,
        signed_in: false,
        login: null,
        fix: "switchboard github login --config /home/me/sb",
      }),
  });
  renderPage(<Settings />);
  const github = await screen.findByRole("region", { name: "GitHub" });
  expect(await within(github).findByText("GitHub: not signed in")).toBeInTheDocument();
  expect(
    within(github).getByText("switchboard github login --config /home/me/sb"),
  ).toBeInTheDocument();
  expect(
    await screen.findByText("Signed in through Tailscale as me@example.com"),
  ).toBeInTheDocument();
  expect(screen.queryByRole("alert")).toBeNull();
});
// end M3c github login

// M4 Task 19: each repo's delivery settings, read-only. Failure modes: a
// repo without a validation block reads as "nothing to check" instead of
// "deliveries are refused"; argv shown as one shell string; the draft
// switch missing; settings offered as editable; an older payload without
// the fields crashes.
test("shows each repository's delivery settings, read-only", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json(accounts()),
    "GET /api/repos": () =>
      json([
        {
          alias: "app",
          default_branch: "main",
          roles: {},
          allow_mcp: false,
          github: "octo/app",
          publish_draft: true,
          checklist: "docs/review-checklist.md",
          macos_network: false,
          validation: [
            { name: "tests", run: ["uv", "run", "pytest", "-q"], cwd: ".", required: true, network: false, timeout_seconds: 600 },
            { name: "lint", run: ["ruff", "check", "."], cwd: "src", required: false, network: true, timeout_seconds: 60 },
          ],
        },
        { alias: "docs", default_branch: "trunk" },
      ]),
  });
  renderPage(<Settings />);
  const app = await screen.findByRole("region", { name: "Delivery settings: app" });
  expect(within(app).getByText("octo/app")).toBeInTheDocument();
  expect(within(app).getByText("draft PRs")).toBeInTheDocument();
  expect(within(app).getByText("docs/review-checklist.md")).toBeInTheDocument();
  const commands = within(app).getByRole("list", { name: "Validation commands" });
  const items = within(commands).getAllByRole("listitem");
  expect(items[0]).toHaveTextContent("tests");
  expect(items[0]).toHaveTextContent("uv run pytest -q");
  expect(items[0]).toHaveTextContent("required");
  expect(items[1]).toHaveTextContent("optional");
  expect(items[1]).toHaveTextContent("network");
  expect(items[1]).toHaveTextContent("in src");
  const docs = screen.getByRole("region", { name: "Delivery settings: docs" });
  expect(within(docs).getByText("not set")).toBeInTheDocument();
  expect(within(docs).getByText(/deliveries are refused/)).toBeInTheDocument();
  expect(within(docs).getByText("ready for review")).toBeInTheDocument();
  for (const region of [app, docs]) {
    expect(within(region).queryByRole("button")).toBeNull();
    expect(within(region).queryByRole("textbox")).toBeNull();
    expect(within(region).queryByRole("checkbox")).toBeNull();
  }
});

// Settings cards fit (failure modes 13-17).
test("the fix command is its own full-width line in code style, with a copy button", async () => {
  const writeText = vi.fn(() => Promise.resolve());
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  const long = "switchboard account login claude-b --config /Users/someone/switchboard-config";
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => {
      const data = healthAccounts();
      data.accounts[1] = { ...data.accounts[1]!, fix: long } as never;
      return json(data);
    },
    "GET /api/repos": () => json([]),
  });
  renderPage(<Settings />, { path: "/settings", route: "/settings" });
  await screen.findByRole("cell", { name: "claude-b" });
  const line = fixRow("claude-b");
  // One cell spanning every column of the table.
  const cells = within(line).getAllByRole("cell");
  expect(cells).toHaveLength(1);
  expect(cells[0]).toHaveAttribute("colspan", "6");
  // The command alone is the code; the label is plain text.
  const code = within(line).getByText(long);
  expect(code.tagName).toBe("CODE");
  expect(code).toHaveClass("fix-command");
  expect(line).toHaveTextContent(`fix: ${long}`);
  // Not in the State cell any more.
  expect(within(row("claude-b")).queryByText(long)).toBeNull();
  // The copy button copies the command, never the label.
  await userEvent.click(within(line).getByRole("button", { name: "Copy the fix for claude-b" }));
  expect(writeText).toHaveBeenCalledWith(long);
  expect(await within(line).findByRole("button", { name: "Copy the fix for claude-b" })).toHaveTextContent(
    "Copied",
  );
  Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
});

test("Check now and the alias never break mid-word; the table scrolls in its own card", async () => {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json(healthAccounts()),
    "GET /api/repos": () => json([]),
  });
  renderPage(<Settings />, { path: "/settings", route: "/settings" });
  await screen.findByRole("cell", { name: "claude-b" });
  for (const alias of ["claude-a", "claude-b", "claude-c", "codex-a"]) {
    expect(within(row(alias)).getByRole("button", { name: `Check ${alias} now` })).toHaveClass("nowrap");
    expect(within(row(alias)).getByText(alias)).toHaveClass("nowrap");
  }
  const table = screen.getByRole("table", { name: "Accounts" });
  expect(table.parentElement).toHaveClass("table-scroll");
});

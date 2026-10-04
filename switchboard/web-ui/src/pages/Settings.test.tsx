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
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { Settings } from "./Settings";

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
  expect(within(row("claude-b")).getByText("fix: switchboard account login claude-b")).toBeInTheDocument();
  // Health detail is text, never markup.
  expect(within(row("claude-b")).getByText("<b>not logged in</b>")).toBeInTheDocument();
  expect(container.querySelector("td b")).toBeNull();
  expect(within(row("claude-c")).getByText("needs re-login")).toBeInTheDocument(); // M2b fallback
  // A cooldown ends by itself: the clear-cooldown command is an override, not a fix.
  expect(within(row("codex-a")).getByText("cooling (weekly) until Oct 09 09:00Z")).toBeInTheDocument();
  expect(within(row("codex-a")).queryByText(/^fix:/)).toBeNull();
  expect(within(row("codex-a")).getByText(/comes back by itself/)).toBeInTheDocument();
  // Fix lines (with --config) are rendered as the server sent them.
  expect(
    within(row("codex-a")).getByText("override: switchboard account enable codex-a --clear-cooldown --config /etc/sb"),
  ).toBeInTheDocument();
  expect(screen.queryByText(/account login claude-a/)).toBeNull();
  expect(container.textContent).not.toContain("/home/me");
  expect(container.textContent).not.toContain("abcd1234");

  await userEvent.click(within(row("claude-b")).getByRole("button", { name: "Check now" }));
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
  const button = within(row("claude-a")).getByRole("button", { name: "Check now" });
  await userEvent.click(button);
  await waitFor(() => expect(button).toBeDisabled());
  expect(within(row("claude-a")).getByText("checking…")).toBeInTheDocument();
  // Other rows can still be checked.
  expect(within(row("claude-b")).getByRole("button", { name: "Check now" })).toBeEnabled();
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
  expect(within(row("claude-a")).getByRole("button", { name: "Check now" })).toBeDisabled();
  expect(await within(row("claude-a")).findByText("checked again")).toBeInTheDocument();
  expect(within(row("claude-a")).getByRole("button", { name: "Check now" })).toBeEnabled();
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

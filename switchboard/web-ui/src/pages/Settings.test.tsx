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
 *    have (user decisions: Tailscale only, no Web Push).
 */
import { screen, within } from "@testing-library/react";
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
  expect(screen.queryByRole("button")).toBeNull();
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

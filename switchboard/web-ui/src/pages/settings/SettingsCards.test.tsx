/*
 * Connection, repository and account cards in plain words (repolish Task 22).
 *
 * Failure modes, written before the code:
 * 1. "Connected as @…" shown while the status query errors (covered in
 *    GithubLogin.test.tsx and LinearCard.test.tsx);
 * 2. the CLI command visible by default (closed "Set up manually");
 * 3. a repo's raw check commands visible by default (closed "Advanced");
 * 4. an account card with no usage shows an empty meter or "NaN%";
 * 5. an account that cannot be reached still reads "Healthy";
 * 6. General still says the old "Signed in through Tailscale as".
 */
import { cleanup, screen, within } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { json, mockApi, renderPage } from "../../test/utils";
import { AccountsSettings } from "./AccountsSettings"; // P2e Task 9
import { General } from "./General";
import { Repositories } from "./Repositories";

afterEach(cleanup);

test("General: signed in via Tailscale, in a sentence", async () => {
  mockApi({ "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }) });
  renderPage(<General />);
  expect(
    await screen.findByText("You're signed in as me@example.com via Tailscale."),
  ).toBeInTheDocument();
});

test("Repositories: checks by name; raw commands only inside a closed Advanced disclosure", async () => {
  mockApi({
    "GET /api/repos": () =>
      json([
        {
          alias: "app",
          default_branch: "main",
          validation: [
            { name: "tests", run: ["uv", "run", "pytest", "-q"], cwd: ".", required: true, network: false, timeout_seconds: 600 },
            { name: "lint", run: ["ruff", "check", "."], cwd: "src", required: false, network: false, timeout_seconds: 60 },
          ],
        },
      ]),
  });
  renderPage(<Repositories />);
  const app = await screen.findByRole("region", { name: "Delivery settings: app" });
  const checks = within(app).getByRole("list", { name: "Checks before delivery" });
  const items = within(checks).getAllByRole("listitem");
  expect(items[0]).toHaveTextContent("tests");
  expect(items[0]).toHaveTextContent("required");
  expect(items[0]).toHaveTextContent("up to 10 min");
  expect(items[1]).toHaveTextContent("lint");
  expect(items[1]).toHaveTextContent("optional");
  expect(items[1]).toHaveTextContent("up to 1 min");
  const advanced = app.querySelector("details");
  expect(advanced).not.toBeNull();
  expect(advanced).not.toHaveAttribute("open");
  expect(advanced?.querySelector("summary")).toHaveTextContent("Advanced");
  expect(advanced).toHaveTextContent("uv run pytest -q");
  // The raw command is nowhere outside the disclosure.
  expect(checks.textContent).not.toContain("pytest");
});

const ACCOUNTS = {
  max_concurrent_runs: 3,
  active_runs: 1,
  capacity: [
    { alias: "claude-a", runtime: "claude", state: "ready", cooldown_until: null, usage_age_s: 0,
      windows: [{ kind: "weekly", used_percent: 72, resets_at: "2026-10-12T12:00:00Z", age_s: 0 }] },
  ],
  accounts: [
    {
      alias: "claude-a", provider: "claude", max_runs: 2, cooldown_until: null, usable: true,
      active_runs: 1, status: "ready", health: "ok", health_detail: "logged in", fix: null,
      usage: [{ kind: "weekly", used_percent: 72, resets_at: "2026-10-12T12:00:00Z" }],
    },
    {
      alias: "claude-b", provider: "claude", max_runs: 1, cooldown_until: null, usable: false,
      active_runs: 0, status: "needs login", health: "auth", fix: "switchboard account login claude-b",
      usage: [],
    },
    {
      alias: "claude-c", provider: "claude", max_runs: 1, cooldown_until: null, usable: true,
      active_runs: 0, status: "not checked", health: "unknown", fix: null, usage: [],
    },
  ],
};

test("Agents: each account card has health, running count, meter and Check now", async () => {
  mockApi({
    "GET /api/personas": () => json([]),
    "GET /api/accounts": () => json(ACCOUNTS),
  });
  renderPage(<AccountsSettings />);
  const a = await screen.findByRole("region", { name: "claude-a" });
  expect(within(a).getByText("Healthy")).toBeInTheDocument();
  expect(within(a).getByText("1 of 2 running")).toBeInTheDocument();
  expect(within(a).getByRole("meter")).toHaveAttribute("aria-valuenow", "28");
  expect(within(a).getByText("28% left")).toBeInTheDocument();
  expect(within(a).getByRole("button", { name: "Check claude-a now" })).toHaveTextContent("Check now");
  const b = screen.getByRole("region", { name: "claude-b" });
  expect(within(b).getByText("Can't reach account")).toBeInTheDocument();
  // The action follows the dash, in the health line.
  expect(b.querySelector(".health-dot")?.textContent).toBe("Can't reach account — Check now");
  expect(within(b).getAllByRole("button", { name: "Check claude-b now" })).toHaveLength(1);
  expect(within(b).queryByRole("meter")).toBeNull();
  expect(b.textContent).not.toMatch(/NaN|undefined/);
});

test("an account never checked says so, not Checking…", async () => {
  mockApi({
    "GET /api/personas": () => json([]),
    "GET /api/accounts": () => json(ACCOUNTS),
  });
  renderPage(<AccountsSettings />);
  const c = await screen.findByRole("region", { name: "claude-c" });
  expect(within(c).getByText("Not checked yet")).toBeInTheDocument();
  expect(within(c).queryByText("Checking…")).toBeNull();
  expect(within(c).getByRole("button", { name: "Check claude-c now" })).toBeEnabled();
});

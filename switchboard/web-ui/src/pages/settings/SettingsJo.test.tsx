/*
 * 083 T7: Settings in the Jo look.
 * Failure modes:
 * 1. the phone home is a plain list, not a Board of Tiles (one Tile per section, each a link);
 * 2. a section page has a section that is not a .card (a bare section floating on the page);
 * 3. Integrations fails to load and the page shows only a notice with no way to retry;
 * 4. Integrations or Settings CSS keeps an in-flow box-shadow.
 */
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { readFileSync } from "node:fs";
import { afterEach, expect, test } from "vitest";
import { App } from "../../App";
import { overview } from "../../test/fixtures";
import { executorStatus } from "../../test/m5Fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../../test/utils";
import { SETTINGS_PAGES } from "./SettingsLayout";

const INTEGRATIONS = {
  github: { signed_in: false, login: null, repos: [] },
  telegram: { configured: true, chat_bound: true, last_sent_at: null },
  mcp: [],
  accounts_href: "/settings/accounts",
};

function api(integrations: () => Response = () => json(INTEGRATIONS)) {
  return mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json({ max_concurrent_runs: 3, active_runs: 0, accounts: [] }),
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "GET /api/executor": () => json(executorStatus()),
    "GET /api/grants": () => json({ active: [], proposed: [], roles: [], kinds: [], repos: ["app"] }),
    "GET /api/github": () => json({ configured: true, signed_in: false, login: null, fix: "x" }),
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    "GET /api/integrations": integrations,
  });
}

afterEach(() => {
  cleanup();
  localStorage.clear();
});

test("the phone home is a Board with one Tile link per section", async () => {
  mockMatchMedia(false);
  api();
  renderPage(<App />, { path: "/settings", route: "/*" });
  await screen.findByRole("heading", { level: 1, name: "Settings" });
  const nav = screen.getByRole("navigation", { name: "Settings" });
  const board = nav.querySelector(".ui-board");
  expect(board).not.toBeNull();
  const tiles = board!.querySelectorAll("a.ui-tile");
  expect(tiles).toHaveLength(SETTINGS_PAGES.length);
  SETTINGS_PAGES.forEach((p, i) => {
    expect(tiles[i]).toHaveAttribute("href", `/settings/${p.slug}`);
    expect(tiles[i]!.textContent).toContain(p.hint);
  });
});

test.each(SETTINGS_PAGES.filter((p) => p.slug !== "general" || true))("$label: every h2 section is a .card", async (p) => {
  mockMatchMedia(true);
  api();
  renderPage(<App />, { path: `/settings/${p.slug}`, route: "/*" });
  await screen.findByRole("heading", { level: 1, name: p.label });
  await waitFor(() => expect(screen.queryAllByRole("heading", { level: 2 }).length).toBeGreaterThan(0));
  await new Promise((r) => setTimeout(r, 50));
  for (const h of screen.queryAllByRole("heading", { level: 2 })) {
    const owner = h.closest("section, article");
    expect(owner, `"${h.textContent}" is in a section`).not.toBeNull();
    expect(owner!.classList.contains("card"), `"${h.textContent}" section is a .card`).toBe(true);
  }
});

test("Integrations that fail to load say so and Retry reads again", async () => {
  mockMatchMedia(true);
  let calls = 0;
  api(() => {
    calls += 1;
    return calls === 1 ? json({ detail: "boom" }, 500) : json(INTEGRATIONS);
  });
  renderPage(<App />, { path: "/settings/integrations", route: "/*" });
  const alert = await screen.findByText(/Integrations could not be read/);
  const notice = alert.closest(".sb-notice") as HTMLElement;
  await userEvent.click(within(notice).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByText(/Integrations could not be read/)).toBeNull());
});

test("the CSS of Settings, Integrations and Issues has no in-flow box-shadow", () => {
  for (const f of ["settings", "integrations", "issues", "action-card-presets", "polish-settings"]) {
    const css = readFileSync(`src/styles/areas/${f}.css`, "utf8");
    expect(css, f).not.toMatch(/box-shadow/);
  }
});

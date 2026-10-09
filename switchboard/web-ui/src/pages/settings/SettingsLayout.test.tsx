/*
 * Settings is six pages under /settings/*.
 *
 * Failure modes:
 * 1. a card loses its query invalidation after the move (covered by
 *    Settings.test.tsx, which runs every card on its new page);
 * 2. /settings/permissions cold on a phone has no way back;
 * 3. desktop /settings renders the grouped list instead of General;
 * 4. an unknown /settings/x shows a blank page;
 * 5. two pages both render the same card (the Accounts card twice).
 */
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { App } from "../../App";
import { overview } from "../../test/fixtures";
import { executorStatus } from "../../test/m5Fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../../test/utils";
import { SETTINGS_PAGES } from "./SettingsLayout";

const ORDER = ["General", "Connections", "Repositories", "Agents & personas", "Permissions", "Advanced"];

function api() {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json({ max_concurrent_runs: 3, active_runs: 0, accounts: [] }),
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "GET /api/executor": () => json(executorStatus()),
    "GET /api/grants": () => json({ active: [], proposed: [], roles: [], kinds: [], repos: ["app"] }), // repolish Task 23
    "GET /api/github": () => json({ configured: true, signed_in: false, login: null, fix: "x" }),
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
  });
}

afterEach(cleanup);

function renderApp(route: string) {
  api();
  return renderPage(<App />, { path: route, route: "/*" });
}

test("the pages are the six, in order", () => {
  expect(SETTINGS_PAGES.map((p) => p.label)).toEqual(ORDER);
});

test("phone /settings is a grouped list of six rows", () => {
  mockMatchMedia(false);
  renderApp("/settings");
  const rows = Array.from(document.querySelectorAll("a.settings-row"));
  expect(rows.map((l) => l.textContent?.trim())).toEqual(ORDER);
  expect(screen.queryByRole("navigation", { name: "Settings" })).toBeNull();
});

test("phone /settings/permissions has a way back", async () => {
  mockMatchMedia(false);
  renderApp("/settings/permissions");
  await screen.findByRole("heading", { level: 1, name: "Permissions" });
  const back = document.querySelector("a.back-link");
  expect(back).toHaveTextContent("Settings");
  expect(back).toHaveAttribute("href", "/settings");
});

test("desktop /settings shows General with a sub-nav", async () => {
  mockMatchMedia(true);
  renderApp("/settings");
  expect(await screen.findByRole("heading", { level: 1, name: "General" })).toBeInTheDocument();
  const nav = screen.getByRole("navigation", { name: "Settings" });
  const links = within(nav).getAllByRole("link");
  expect(links.map((l) => l.textContent?.trim())).toEqual(ORDER);
  expect(links[0]).toHaveAttribute("aria-current", "page");
  expect(links[1]).not.toHaveAttribute("aria-current");
});

test("an unknown settings page says Not found. inside the layout", async () => {
  mockMatchMedia(true);
  renderApp("/settings/nope");
  expect(await screen.findByText("Not found.")).toBeInTheDocument();
  expect(screen.getByRole("navigation", { name: "Settings" })).toBeInTheDocument();
});

const CARDS: Record<string, string[]> = {
  general: ["Access", "App"],
  connections: ["GitHub", "Linear"],
  repositories: ["Configured repositories"],
  agents: ["Personas", "Accounts"],
  permissions: ["Permission presets", "Permission grants"], // repolish Task 23
  advanced: ["Workflow executor"],
};

test.each(SETTINGS_PAGES)("$label holds exactly its cards", async (p) => {
  mockMatchMedia(true);
  renderApp(`/settings/${p.slug}`);
  await screen.findByRole("heading", { level: 1, name: p.label });
  // The cards load from mocked endpoints; wait until the page has them all.
  await waitFor(() => {
    const h2s = screen.queryAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    expect(h2s).toEqual(CARDS[p.slug]);
  });
});

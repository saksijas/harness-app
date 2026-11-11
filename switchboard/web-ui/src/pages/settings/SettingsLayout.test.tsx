/*
 * Settings is six groups under /settings/* (P2e Task 9).
 *
 * Failure modes:
 * 1. a card loses its query invalidation after the move (covered by
 *    Settings.test.tsx, which runs every card on its new page);
 * 2. a phone cold on /settings/accounts has no way back to the list;
 * 3. /settings renders nothing: General on desktop, the grouped list on a phone;
 * 4. an unknown /settings/x shows a blank page;
 * 5. two groups both render the same card (the Accounts card twice);
 * 6. old links (/settings/access, /settings/permissions) land nowhere;
 * 7. the Appearance choice does not apply or persist, or Advanced is not folded.
 */
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { App } from "../../App";
import { overview } from "../../test/fixtures";
import { executorStatus } from "../../test/m5Fixtures";
import { json, mockApi, mockMatchMedia, renderPage } from "../../test/utils";
import { SETTINGS_PAGES } from "./SettingsLayout";

const ORDER = ["General", "Repositories", "Agents", "Accounts", "Integrations", "Improve", "Advanced"]; // P5a Task 8: Improve

function api() {
  mockApi({
    "GET /api/me": () => json({ email: "me@example.com", auth_enabled: false }),
    "GET /api/accounts": () => json({ max_concurrent_runs: 3, active_runs: 0, accounts: [] }),
    "GET /api/repos": () => json([{ alias: "app", default_branch: "main" }]),
    "GET /api/personas": () => json([]),
    "GET /api/executor": () => json(executorStatus()),
    "GET /api/grants": () => json({ active: [], proposed: [], roles: [], kinds: [], repos: ["app"] }),
    "GET /api/github": () => json({ configured: true, signed_in: false, login: null, fix: "x" }),
    "GET /api/overview": () => json(overview()),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    // Pair Task 24
    "GET /api/integrations": () =>
      json({
        github: { signed_in: false, login: null, repos: [] },
        telegram: { configured: true, chat_bound: true, last_sent_at: null },
        mcp: [],
        accounts_href: "/settings/accounts",
      }),
    // end Pair Task 24
  });
}

afterEach(() => {
  cleanup();
  localStorage.clear();
  document.documentElement.removeAttribute("data-theme");
});

function renderApp(route: string) {
  api();
  return renderPage(<App />, { path: route, route: "/*" });
}

test("the groups are in order (the six and Improve)", () => {
  expect(SETTINGS_PAGES.map((p) => p.label)).toEqual(ORDER);
});

test("desktop /settings is General under a side nav", async () => {
  mockMatchMedia(true);
  renderApp("/settings");
  expect(await screen.findByRole("heading", { level: 1, name: "General" })).toBeInTheDocument();
  const nav = screen.getByRole("navigation", { name: "Settings" });
  const links = within(nav).getAllByRole("link");
  expect(links.map((l) => l.textContent?.trim())).toEqual(ORDER);
  expect(links[0]).toHaveAttribute("aria-current", "page");
  expect(links[1]).not.toHaveAttribute("aria-current");
});

test("phone /settings is a grouped list, with no page open", async () => {
  mockMatchMedia(false);
  renderApp("/settings");
  expect(await screen.findByRole("heading", { level: 1, name: "Settings" })).toBeInTheDocument();
  const list = screen.getByRole("navigation", { name: "Settings" });
  const links = within(list).getAllByRole("link");
  expect(links).toHaveLength(ORDER.length);
  links.forEach((l, i) => expect(l.textContent?.trim()).toMatch(new RegExp(`^${ORDER[i]}`)));
  expect(screen.queryByText("Appearance")).not.toBeInTheDocument();
});

test("a phone group has a way back to the list", async () => {
  mockMatchMedia(false);
  renderApp("/settings/accounts");
  await screen.findByRole("heading", { level: 1, name: "Accounts" });
  expect(screen.getByRole("link", { name: "‹ Settings" })).toHaveAttribute("href", "/settings");
  expect(screen.queryByRole("navigation", { name: "Settings" })).not.toBeInTheDocument();
});

test.each([
  ["/settings/access", "General"],
  ["/settings/permissions", "Repositories"],
  ["/settings/connections", "Integrations"], // Pair Task 24: Connections became Integrations
])("the old %s opens %s", async (from, heading) => {
  mockMatchMedia(true);
  renderApp(from);
  expect(await screen.findByRole("heading", { level: 1, name: heading })).toBeInTheDocument();
});

test("an unknown settings page says Not found. inside the layout", async () => {
  mockMatchMedia(true);
  renderApp("/settings/nope");
  expect(await screen.findByText("Not found.")).toBeInTheDocument();
  expect(screen.getByRole("navigation", { name: "Settings" })).toBeInTheDocument();
});

const CARDS: Record<string, string[]> = {
  general: ["Account", "Appearance", "Chat look", "Notifications"], // 048 Task 7: Chat look
  // Pair Task 24; Connectors Task 8: Subscription connectors; orchestrator first: Agents' questions
  integrations: [
    "GitHub", "Linear", "GitHub issues", "Telegram", "MCP servers", "Installed from chat", "Subscription connectors",
    "Agents' questions", "Accounts",
  ],
  repositories: ["Configured repositories", "Permission presets", "Permission grants"],
  agents: ["Personas"],
  accounts: ["Accounts"],
  // P5a Task 8; 032 Task 4, a deliberate change: + Research Scout; 033 Task 4: + learned
  improve: ["Your bucket list", "Ideas found", "Paste ideas", "Research Scout", "What Switchboard learned", "This week"],
  advanced: ["Workflow engine"],
};

test.each(SETTINGS_PAGES)("$label holds exactly its cards", async (p) => {
  mockMatchMedia(true);
  renderApp(`/settings/${p.slug}`);
  await screen.findByRole("heading", { level: 1, name: p.label });
  await waitFor(() => {
    const h2s = screen.queryAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    expect(h2s).toEqual(CARDS[p.slug]);
  });
});

test("Appearance sets and saves the theme", async () => {
  mockMatchMedia(true);
  renderApp("/settings/general");
  const group = await screen.findByRole("radiogroup", { name: "Appearance" });
  expect(within(group).getByRole("radio", { name: "System" })).toBeChecked();
  fireEvent.click(within(group).getByRole("radio", { name: "Light" }));
  expect(document.documentElement.getAttribute("data-theme")).toBe("light");
  expect(localStorage.getItem("sb.theme")).toBe("light");
  expect(within(group).getByRole("radio", { name: "Light" })).toBeChecked();
  fireEvent.click(within(group).getByRole("radio", { name: "System" }));
  expect(document.documentElement.hasAttribute("data-theme")).toBe(false);
  expect(localStorage.getItem("sb.theme")).toBeNull();
});

// 048 Task 7 (spec §4)
test("Chat look sets and saves the look on this device", async () => {
  mockMatchMedia(true);
  renderApp("/settings/general");
  const group = await screen.findByRole("radiogroup", { name: "Chat look" });
  expect(within(group).getByRole("radio", { name: /^Auto/ })).toBeChecked();
  fireEvent.click(within(group).getByRole("radio", { name: "Hybrid" }));
  expect(document.documentElement.getAttribute("data-look")).toBe("hybrid");
  expect(localStorage.getItem("sb.look")).toBe("hybrid");
  fireEvent.click(within(group).getByRole("radio", { name: "Terminal" }));
  expect(document.documentElement.getAttribute("data-look")).toBe("terminal");
  fireEvent.click(within(group).getByRole("radio", { name: /^Auto/ }));
  expect(localStorage.getItem("sb.look")).toBeNull();
});

test("Advanced is folded under a plain warning", async () => {
  mockMatchMedia(true);
  renderApp("/settings/advanced");
  const summary = await screen.findByText("You probably don't need this");
  expect((summary.closest("details") as HTMLDetailsElement).open).toBe(false);
});

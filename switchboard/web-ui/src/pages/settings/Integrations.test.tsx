/*
 * Settings -> Integrations (Pair Task 24). Ways it can fail, written first:
 * 1. a server name or a check's detail rendered as HTML;
 * 2. protection or push shown as fine when the server said it could not read;
 * 3. an unpinned server shown as pinned, or allow_mcp off shown on;
 * 4. Telegram offering a connect form (it is status only).
 */
import { cleanup, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test } from "vitest";
import { json, mockApi, renderPage } from "../../test/utils";
import { Integrations } from "./Integrations";

const HOSTILE = "<img src=x onerror=alert(1)>";
const DATA = {
  github: {
    signed_in: true,
    login: "octo",
    repos: [
      { alias: "app", slug: "o/app", push: "yes", protection: "unreadable", detail: `unreadable: ${HOSTILE}; fix: x` },
    ],
  },
  telegram: { configured: true, chat_bound: false, last_sent_at: null },
  mcp: [
    { repo: "app", runtime: "claude", name: `docs${HOSTILE}`, defined: true, pinned: false, allow_mcp: false, last_used_at: null },
    { repo: "app", runtime: "codex", name: "db", defined: false, pinned: true, allow_mcp: true, last_used_at: "2026-10-19T10:00:00+00:00" },
  ],
  accounts_href: "/settings/accounts",
};

afterEach(cleanup);

test("the tables say what the server said, as text", async () => {
  mockApi({
    "GET /api/integrations": () => json(DATA),
    "GET /api/github": () => json({ configured: true, signed_in: true, login: "octo", fix: null }),
  });
  renderPage(<Integrations />);
  const repos = await screen.findByRole("table", { name: "GitHub repository checks" });
  expect(within(repos).getByText("Could not read")).toBeInTheDocument();
  expect(within(repos).getByText("Can push")).toBeInTheDocument();
  expect(repos).toHaveTextContent(HOSTILE);
  const mcp = screen.getByRole("table", { name: "MCP servers" });
  expect(mcp.querySelector("img")).toBeNull();
  const [first, second] = within(mcp).getAllByRole("row").slice(1) as [HTMLElement, HTMLElement];
  expect(first).toHaveTextContent("Not pinned");
  expect(within(first).getByText("off")).toBeInTheDocument();
  expect(second).toHaveTextContent("Pinned");
  expect(second).toHaveTextContent("(not on the default branch)");
  expect(screen.getByText(/No chat is bound/)).toBeInTheDocument();
  expect(screen.getByText(/Last message sent: never/)).toBeInTheDocument();
  expect(screen.queryByRole("textbox", { name: /telegram|token/i })).toBeNull();
  expect(screen.getByRole("link", { name: /agent accounts/ })).toHaveAttribute("href", "/settings/accounts");
});

// Connectors Task 8: ways the Connectors block can fail, written first:
// 1. a connector name rendered as HTML; 2. its scope (the orchestrator, a
// repo) or last use missing; 3. a server without the field breaks the page.
test("the Connectors block lists each connector and where it loads", async () => {
  mockApi({
    "GET /api/integrations": () =>
      json({
        ...DATA,
        connectors: [
          { runtime: "claude", name: `Linear${HOSTILE}`, scope: "orchestrator", last_used_at: null },
          { runtime: "codex", name: "linear", scope: "repo:app", last_used_at: "2026-10-19T10:00:00+00:00" },
        ],
      }),
    "GET /api/github": () => json({ configured: true, signed_in: true, login: "octo", fix: null }),
  });
  renderPage(<Integrations />);
  const table = await screen.findByRole("table", { name: "Subscription connectors" });
  expect(table.querySelector("img")).toBeNull();
  const [first, second] = within(table).getAllByRole("row").slice(1) as [HTMLElement, HTMLElement];
  expect(first).toHaveTextContent(`Linear${HOSTILE}`);
  expect(first).toHaveTextContent("Orchestrator");
  expect(first).toHaveTextContent("never");
  expect(second).toHaveTextContent("Planner and builder of app");
  expect(second).toHaveTextContent("codex");
});

test("no connectors: a plain line, also from a server without the field", async () => {
  mockApi({
    "GET /api/integrations": () => json(DATA),
    "GET /api/github": () => json({ configured: true, signed_in: true, login: "octo", fix: null }),
  });
  renderPage(<Integrations />);
  expect(await screen.findByText(/No subscription connectors are listed/)).toBeInTheDocument();
});

// 049 Task 10: ways the installed list can fail, written first: 1. a name
// rendered as HTML; 2. the scope missing; 3. no hint to remove in chat.
test("servers installed from chat are listed per scope", async () => {
  mockApi({
    "GET /api/integrations": () => json(DATA),
    "GET /api/github": () => json({ configured: true, signed_in: true, login: "octo", fix: null }),
    "GET /api/mcp-installs": () =>
      json({
        installs: [
          {
            id: "mi_1", scope: "@jam:app", scope_label: "jams on app", name: `sentry${HOSTILE}`,
            action: "install", transport: "http", command: null, args: [], url: "https://mcp.sentry.dev/mcp",
            env_keys: [], header_keys: ["Authorization"], filled_keys: ["Authorization"], package: null,
            state: "active", tools: [{ name: "search", read_only: true }], error: null, diff: null,
            created_at: "2026-11-03T10:00:00+00:00",
          },
        ],
      }),
  });
  renderPage(<Integrations />);
  const table = await screen.findByRole("table", { name: "Servers installed from chat" });
  expect(table.querySelector("img")).toBeNull();
  expect(table).toHaveTextContent(`sentry${HOSTILE}`);
  expect(table).toHaveTextContent("jams on app");
  expect(screen.getByText(/ask the orchestrator in chat/)).toBeInTheDocument();
});

// 083 S2: the GitHub rows are a server snapshot. Ways it can fail, written
// first: 1. no age or no Refresh; 2. Refresh not reaching the server, or not
// saying it is working; 3. an empty snapshot not saying it is refreshing.
test("the repository checks say how old they are, and Refresh asks the server", async () => {
  const at = new Date(Date.now() - 3 * 60_000).toISOString();
  const calls = mockApi({
    "GET /api/integrations": () => json({ ...DATA, as_of: at, refreshing: false }),
    "GET /api/github": () => json({ configured: true, signed_in: true, login: "octo", fix: null }),
    "POST /api/integrations/refresh": () => json({ ...DATA, as_of: at, refreshing: true }, 202),
  });
  renderPage(<Integrations />);
  expect(await screen.findByText("As of 3 min ago")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(calls.some((c) => c.method === "POST" && c.path === "/api/integrations/refresh")).toBe(true));
  expect(await screen.findByText("Refreshing…")).toBeInTheDocument();
});

test("an empty snapshot says it is refreshing", async () => {
  mockApi({
    "GET /api/integrations": () =>
      json({ ...DATA, github: { signed_in: false, login: null, repos: [] }, as_of: null, refreshing: true }),
    "GET /api/github": () => json({ configured: true, signed_in: true, login: "octo", fix: null }),
  });
  renderPage(<Integrations />);
  expect(await screen.findByText("Refreshing…")).toBeInTheDocument();
  expect(screen.queryByRole("table", { name: "GitHub repository checks" })).toBeNull();
});

// fix round 1: a failed refresh after a good one keeps the age and says why
test("a failed refresh keeps the age and says why", async () => {
  const at = new Date(Date.now() - 3 * 60_000).toISOString();
  mockApi({
    "GET /api/integrations": () =>
      json({ ...DATA, as_of: at, refreshing: false, refresh_error: "an unexpected error (RuntimeError)" }),
    "GET /api/github": () => json({ configured: true, signed_in: true, login: "octo", fix: null }),
  });
  renderPage(<Integrations />);
  expect(await screen.findByText("As of 3 min ago")).toBeInTheDocument();
  expect(screen.getByText(/Couldn't refresh: an unexpected error \(RuntimeError\)\./)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
});

// 086 T7 (spec §7): Telegram's health panel. Ways it can fail, written first:
// 1. a check missing, or its status shown by colour alone (no word);
// 2. a check's words rendered as HTML;
// 3. "Send a test" not reaching Core, or tappable twice while it is sent;
// 4. a 429 shown as a failure instead of "one a minute";
// 5. the last test's time and seconds missing, or a late test shown as sent;
// 6. "Send a test" offered while Telegram is off (Core answers 409).
const BASE = { "GET /api/integrations": () => json(DATA), "GET /api/github": () => json({ configured: true, signed_in: true, login: "octo", fix: null }) };
const CHECKS = [
  { id: "configured", status: "ok", words: "Telegram is on", since: null },
  { id: "reading", status: "fail", words: `Telegram replies are not being read (last read 4 min ago)${HOSTILE}`, since: null },
  { id: "sending", status: "ok", words: "Telegram sends go out", since: null },
  { id: "rejected", status: "warn", words: "Telegram refused 1 message today", since: null },
  { id: "monitor", status: "ok", words: "The notification monitor is running", since: null },
];
const notifyHealth = (last_test: unknown = null, checks = CHECKS) => ({ status: "fail", checks, last_test, job_last_run: null });

test("the Telegram panel lists each check with a word, and the last test", async () => {
  const sent = { item_id: "at_1", at: "2026-11-12T12:01:03+00:00", sent_at: "2026-11-12T12:01:04+00:00", seconds: 1.2, outcome: "sent", late: false };
  mockApi({ ...BASE, "GET /api/notify/health": () => json(notifyHealth(sent)) });
  renderPage(<Integrations />);
  const list = await screen.findByRole("list", { name: "Notifications" });
  const rows = within(list).getAllByRole("listitem");
  expect(rows.map((r) => r.textContent)).toEqual([
    "OKTelegram is on",
    `FailingTelegram replies are not being read (last read 4 min ago)${HOSTILE}`,
    "OKTelegram sends go out",
    "WarningTelegram refused 1 message today",
    "OKThe notification monitor is running",
  ]);
  expect(list.querySelector("img")).toBeNull();
  expect(rows[1]!.querySelector(".ui-badge svg")).not.toBeNull(); // an icon with the word
  const at = new Date(sent.sent_at).toLocaleTimeString("en-GB", { hour12: false });
  expect(screen.getByText(`Last test: Sent ${at} (1.2 s)`)).toBeInTheDocument();
});

test("a dropped test says so", async () => {
  const dropped = { item_id: "at_1", at: "2026-11-12T12:01:03+00:00", sent_at: null, seconds: null, outcome: "dropped", late: true };
  mockApi({ ...BASE, "GET /api/notify/health": () => json(notifyHealth(dropped)) });
  renderPage(<Integrations />);
  expect(await screen.findByText("Last test: Not sent (dropped)")).toBeInTheDocument();
});

test("a late test says so", async () => {
  const late = { item_id: "at_1", at: "2026-11-12T12:01:03+00:00", sent_at: null, seconds: null, outcome: null, late: true };
  mockApi({ ...BASE, "GET /api/notify/health": () => json(notifyHealth(late)) });
  renderPage(<Integrations />);
  expect(await screen.findByText("Last test: Not sent after 60 s")).toBeInTheDocument();
});

test("Send a test posts once, is busy while it goes, and a 429 says one a minute", async () => {
  let answer = () => json({ item_id: "at_2" }, 202);
  let release: () => void = () => {};
  const calls = mockApi({
    ...BASE,
    "GET /api/notify/health": () => json(notifyHealth()),
    "POST /api/notify/test": () =>
      new Promise<Response>((resolve) => {
        release = () => resolve(answer());
      }),
  });
  renderPage(<Integrations />);
  const button = await screen.findByRole("button", { name: "Send a test" });
  await userEvent.click(button);
  await waitFor(() => expect(button).toHaveAttribute("aria-busy", "true"));
  await userEvent.click(button); // busy: ignored
  release();
  await waitFor(() => expect(button).not.toHaveAttribute("aria-busy"));
  expect(calls.filter((c) => c.method === "POST" && c.path === "/api/notify/test")).toHaveLength(1);
  answer = () => json({ detail: "One test a minute. Try again shortly." }, 429);
  await userEvent.click(button);
  release();
  expect(await screen.findByText("One test a minute. Try again shortly.")).toBeInTheDocument();
  expect(screen.queryByText(/The test was not sent/)).toBeNull();
});

test("Telegram off: info only, no Send a test", async () => {
  const off = [{ id: "configured", status: "info", words: "Telegram is off", since: null }];
  mockApi({ ...BASE, "GET /api/notify/health": () => json({ ...notifyHealth(null, off), status: "ok" }) });
  renderPage(<Integrations />);
  const list = await screen.findByRole("list", { name: "Notifications" });
  expect(list).toHaveTextContent("InfoTelegram is off");
  expect(screen.queryByRole("button", { name: "Send a test" })).toBeNull();
});

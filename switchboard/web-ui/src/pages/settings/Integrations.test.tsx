/*
 * Settings -> Integrations (Pair Task 24). Ways it can fail, written first:
 * 1. a server name or a check's detail rendered as HTML;
 * 2. protection or push shown as fine when the server said it could not read;
 * 3. an unpinned server shown as pinned, or allow_mcp off shown on;
 * 4. Telegram offering a connect form (it is status only).
 */
import { cleanup, screen, within } from "@testing-library/react";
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

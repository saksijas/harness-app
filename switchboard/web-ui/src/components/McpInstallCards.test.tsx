/*
 * 049 Task 10: the MCP install cards in Chat. Ways they can fail, written
 * first:
 * 1. a key's field is a plain text input (a secret shown on screen);
 * 2. Approve offered before Core says ready, or Retry/Discard missing on a
 *    failure;
 * 3. a re-pin shown without what changes;
 * 4. a typed value kept in the page after it was saved;
 * 5. a server-sent name, url or error rendered as HTML.
 */
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { McpInstallCards } from "./McpInstallCards";

const HOSTILE = "<img src=x onerror=alert(1)>";

function install(id: string, over: Record<string, unknown> = {}) {
  return {
    id,
    scope: "@orchestrator",
    scope_label: "the orchestrator",
    name: "sentry",
    action: "install",
    transport: "http",
    command: null,
    args: [],
    url: "https://mcp.sentry.dev/mcp",
    env_keys: [],
    header_keys: ["Authorization"],
    filled_keys: [],
    package: null,
    state: "needs_secrets",
    tools: null,
    error: null,
    diff: null,
    created_at: "2026-11-03T10:00:00+00:00",
    ...over,
  };
}

function list(...rows: unknown[]) {
  return () => json({ installs: rows });
}

afterEach(cleanup);

test("renders key inputs as password fields", async () => {
  mockApi({ "GET /api/mcp-installs": list(install("mi_1", { env_keys: ["TOKEN"] })) });
  renderPage(<McpInstallCards />);
  const region = await screen.findByRole("region", { name: /MCP servers waiting/ });
  for (const key of ["TOKEN", "Authorization"]) {
    const input = within(region).getByLabelText(key) as HTMLInputElement;
    expect(input.type).toBe("password");
  }
  expect(region).toHaveTextContent("Install sentry for the orchestrator");
  expect(region).toHaveTextContent("Claude agents only");
  expect(within(region).queryByRole("button", { name: "Approve" })).toBeNull();
});

test("approve only in ready", async () => {
  const calls = mockApi({
    "GET /api/mcp-installs": list(
      install("mi_1", { state: "probing" }),
      install("mi_2", {
        name: "linear",
        state: "ready",
        filled_keys: ["Authorization"],
        tools: [
          { name: "search", read_only: true },
          { name: "create_issue", read_only: false },
        ],
      }),
    ),
    "POST /api/mcp-installs/mi_2/approve": () => json(install("mi_2", { state: "active" })),
  });
  renderPage(<McpInstallCards />);
  const region = await screen.findByRole("region", { name: /MCP servers waiting/ });
  const [probing, ready] = [...region.querySelectorAll<HTMLElement>("[data-mcp-install-id]")] as [
    HTMLElement,
    HTMLElement,
  ];
  expect(within(probing).queryByRole("button", { name: "Approve" })).toBeNull();
  expect(probing).toHaveTextContent("Checking the server");
  expect(ready).toHaveTextContent("search runs without asking");
  expect(ready).toHaveTextContent("create_issue asks");
  fireEvent.click(within(ready).getByRole("button", { name: "Approve" }));
  await waitFor(() =>
    expect(calls).toContainEqual({ method: "POST", path: "/api/mcp-installs/mi_2/approve", body: undefined }),
  );
});

test("retry and discard in failed", async () => {
  const calls = mockApi({
    "GET /api/mcp-installs": list(install("mi_1", { state: "failed", error: `boom ${HOSTILE}` })),
    "POST /api/mcp-installs/mi_1/retry": () => json(install("mi_1", { state: "probing" })),
    "POST /api/mcp-installs/mi_1/discard": () => json(install("mi_1", { state: "discarded" })),
  });
  renderPage(<McpInstallCards />);
  const region = await screen.findByRole("region", { name: /MCP servers waiting/ });
  expect(region.querySelector("img")).toBeNull();
  expect(region).toHaveTextContent(HOSTILE);
  expect(within(region).queryByRole("button", { name: "Approve" })).toBeNull();
  fireEvent.click(within(region).getByRole("button", { name: "Retry" }));
  fireEvent.click(within(region).getByRole("button", { name: "Discard" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(2));
  expect(calls).toContainEqual({ method: "POST", path: "/api/mcp-installs/mi_1/retry", body: undefined });
});

test("shows diff for re-pin", async () => {
  mockApi({
    "GET /api/mcp-installs": list(
      install("mi_1", {
        state: "ready",
        diff: {
          changed: ["args"],
          keys_added: ["ORG"],
          keys_removed: [],
          version_from: "1.0.0",
          version_to: "1.1.0",
          tools_added: ["delete"],
          tools_removed: ["write"],
        },
      }),
    ),
  });
  renderPage(<McpInstallCards />);
  const diff = await screen.findByLabelText("Changes against the installed server");
  expect(diff).toHaveTextContent("Version: 1.0.0 → 1.1.0");
  expect(diff).toHaveTextContent("New keys: ORG");
  expect(diff).toHaveTextContent("New tools: delete");
  expect(diff).toHaveTextContent("Tools gone: write");
});

test("never renders a value after save", async () => {
  const calls = mockApi({
    "GET /api/mcp-installs": list(install("mi_1")),
    "POST /api/mcp-installs/mi_1/secrets": () => json(install("mi_1", { state: "probing", filled_keys: ["Authorization"] })),
  });
  renderPage(<McpInstallCards />);
  const input = (await screen.findByLabelText("Authorization")) as HTMLInputElement;
  fireEvent.change(input, { target: { value: "Bearer sk-live-1" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(calls).toContainEqual({
      method: "POST",
      path: "/api/mcp-installs/mi_1/secrets",
      body: { values: { Authorization: "Bearer sk-live-1" } },
    }),
  );
  await waitFor(() => expect((screen.getByLabelText("Authorization") as HTMLInputElement).value).toBe(""));
  expect(document.body.innerHTML).not.toContain("sk-live-1");
});

test("nothing open: no region", async () => {
  const calls = mockApi({ "GET /api/mcp-installs": list() });
  renderPage(<McpInstallCards />);
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(screen.queryByRole("region", { name: /MCP servers waiting/ })).toBeNull();
});

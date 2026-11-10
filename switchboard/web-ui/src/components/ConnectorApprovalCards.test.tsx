/*
 * Connectors Task 8: the orchestrator's connector writes on the dashboard.
 * Ways it can fail, written first:
 * 1. a card shown when nothing waits (or for an answered write);
 * 2. the connector, the tool or the input lines rendered as HTML;
 * 3. Allow and Deny posting to the wrong route, or the wrong approval;
 * 4. an "Always allow" offered (a connector write is asked every time).
 */
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { json, mockApi, renderPage } from "../test/utils";
import { ConnectorApprovalCards } from "./ConnectorApprovalCards";

const HOSTILE = "<img src=x onerror=alert(1)>";

function approval(id: string, over: Record<string, unknown> = {}) {
  return {
    id,
    connector: "Linear",
    tool: "mcp__claude_ai_Linear__create_issue",
    lines: [`title: ${HOSTILE}`],
    created_at: "2026-10-20T10:00:00+00:00",
    ...over,
  };
}

afterEach(cleanup);

test("nothing waiting: no card", async () => {
  const calls = mockApi({
    "GET /api/connector-approvals": () => json({ pending: [], timeout_seconds: 300 }),
  });
  renderPage(<ConnectorApprovalCards />);
  await waitFor(() => expect(calls).toHaveLength(1));
  expect(screen.queryByRole("region", { name: /connector writes/i })).toBeNull();
});

test("each waiting write is a card with Allow and Deny, as text", async () => {
  const calls = mockApi({
    "GET /api/connector-approvals": () =>
      json({ pending: [approval("ca_1"), approval("ca_2", { connector: "Notion" })], timeout_seconds: 300 }),
    "POST /api/connector-approvals/ca_1/allow": () => json({ id: "ca_1", status: "allowed" }),
    "POST /api/connector-approvals/ca_2/deny": () => json({ id: "ca_2", status: "denied" }),
  });
  renderPage(<ConnectorApprovalCards />);
  const region = await screen.findByRole("region", { name: /connector writes/i });
  expect(region.querySelector("img")).toBeNull();
  expect(region).toHaveTextContent(HOSTILE);
  expect(region).toHaveTextContent("mcp__claude_ai_Linear__create_issue");
  const cards = region.querySelectorAll<HTMLElement>("[data-connector-approval-id]");
  expect(cards).toHaveLength(2);
  const [first, second] = [...cards] as [HTMLElement, HTMLElement];
  expect(first).toHaveTextContent("Linear");
  expect(second).toHaveTextContent("Notion");
  for (const card of [first, second]) {
    const labels = within(card).getAllByRole("button").map((b) => b.textContent ?? "");
    expect(labels.some((l) => /always/i.test(l))).toBe(false);
  }
  fireEvent.click(within(first).getByRole("button", { name: "Allow" }));
  fireEvent.click(within(second).getByRole("button", { name: "Deny" }));
  await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(2));
  expect(calls).toContainEqual({ method: "POST", path: "/api/connector-approvals/ca_1/allow", body: undefined });
  expect(calls).toContainEqual({ method: "POST", path: "/api/connector-approvals/ca_2/deny", body: undefined });
});

// 075 Task 3: a tap in flight shows Sending… and a second tap sends nothing;
// a refusal says why and the buttons come back.
test("a tap in flight disables Allow and Deny; a failure re-enables them", async () => {
  let answer: (r: Response) => void = () => {};
  const calls = mockApi({
    "GET /api/connector-approvals": () => json({ pending: [approval("ca_1")], timeout_seconds: 300 }),
    "POST /api/connector-approvals/ca_1/allow": () => new Promise<Response>((done) => (answer = done)),
  });
  renderPage(<ConnectorApprovalCards />);
  const region = await screen.findByRole("region", { name: /connector writes/i });
  const allow = within(region).getByRole("button", { name: "Allow" });
  fireEvent.click(allow);
  await waitFor(() => expect(allow).toBeDisabled());
  expect(within(region).getByRole("button", { name: "Deny" })).toBeDisabled();
  expect(within(region).getByRole("status")).toHaveTextContent("Sending…");
  fireEvent.click(allow);
  fireEvent.click(within(region).getByRole("button", { name: "Deny" }));
  expect(calls.filter((c) => c.method === "POST")).toHaveLength(1);
  answer(json({ detail: "this write timed out" }, 409));
  expect(await within(region).findByText(/this write timed out/)).toBeInTheDocument();
  expect(allow).toBeEnabled();
});
// end 075 Task 3

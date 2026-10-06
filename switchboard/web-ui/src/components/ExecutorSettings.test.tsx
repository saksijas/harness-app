/*
 * M5 Task 11 failure modes for the executor section of Settings (written first):
 * 1. A failed acceptance check shows no fix line, so the operator cannot act.
 * 2. "Not started" (no acceptance has run) reads as a pass, or as an empty
 *    table with no explanation.
 * 3. The setting, what new admissions get, or why, is missing.
 * 4. A server without /api/executor (404) shows an error or a heading; any
 *    other failure is silent.
 * 5. A detail, fix or reason from the API becomes markup.
 * 6. On a phone the table scrolls sideways: it must be cards like the
 *    accounts table (explicit roles and data-labels).
 * 7. The section offers an action (it is read-only: the setting changes in
 *    switchboard.yaml, the repair is a CLI).
 *
 * M5 final fix C (product review), failure modes written first:
 * 8. "New deliveries get" reads "langgraph (setting)": the word the API sends
 *    for "because delivery.executor says so" means nothing to the operator. It
 *    reads "(delivery.executor)". Any other reason (a failed acceptance, a
 *    missing graph) is shown exactly as sent, and a reason that merely
 *    contains the word is not rewritten.
 */
import { screen, within } from "@testing-library/react";
import { expect, test } from "vitest";
import { check, executorStatus } from "../test/m5Fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { ExecutorSettings } from "./ExecutorSettings";

const ROUTE = "GET /api/executor";

test("the setting, what new admissions get and why", async () => {
  mockApi({ [ROUTE]: () => json(executorStatus({ setting: "python", new_admissions: "python", reason: "delivery.executor is python" })) });
  renderPage(<ExecutorSettings />);
  const section = await screen.findByRole("region", { name: /workflow executor/i });
  expect(within(section).getByText(/setting/i).parentElement?.textContent).toContain("python");
  const admissions = within(section).getByText(/new deliveries/i).parentElement;
  expect(admissions?.textContent).toContain("python");
  expect(admissions?.textContent).toContain("delivery.executor is python");
});

// M5 final fix C
test("the reason 'setting' is shown as delivery.executor", async () => {
  mockApi({ [ROUTE]: () => json(executorStatus({ new_admissions: "langgraph", reason: "setting" })) });
  renderPage(<ExecutorSettings />);
  const section = await screen.findByRole("region", { name: /workflow executor/i });
  const admissions = within(section).getByText(/new deliveries/i).parentElement;
  expect(admissions?.textContent).toBe("New deliveries getlanggraph (delivery.executor)");
  expect(section.textContent).not.toContain("(setting)");
});

test("another reason is shown exactly as sent", async () => {
  for (const reason of ["langgraph unavailable: not started", "settings changed", "default"]) {
    mockApi({ [ROUTE]: () => json(executorStatus({ new_admissions: "python", reason })) });
    const { unmount } = renderPage(<ExecutorSettings />);
    const section = await screen.findByRole("region", { name: /workflow executor/i });
    expect(within(section).getByText(/new deliveries/i).parentElement?.textContent).toContain(`python (${reason})`);
    unmount();
  }
});
// end M5 final fix C

test("a failed check shows its fix as text, and a passing check none", async () => {
  mockApi({
    [ROUTE]: () =>
      json(
        executorStatus({
          new_admissions: "python",
          reason: "langgraph acceptance failed",
          acceptance: [
            check({ name: "pins", ok: true, detail: "langgraph 1.2.5", fix: "" }),
            check({
              name: "licences",
              ok: false,
              detail: "langgraph-api is installed",
              fix: "uninstall the distribution named <b>langgraph-api</b>",
            }),
          ],
        }),
      ),
  });
  const { container } = renderPage(<ExecutorSettings />);
  const table = await screen.findByRole("table", { name: /acceptance/i });
  const rows = within(table).getAllByRole("row").slice(1);
  expect(rows).toHaveLength(2);
  expect(rows[0]?.textContent).toContain("pins");
  expect(rows[0]?.textContent).toMatch(/pass/i);
  expect(rows[0]?.textContent).not.toMatch(/fix:/i);
  expect(rows[1]?.textContent).toContain("licences");
  expect(rows[1]?.textContent).toMatch(/fail/i);
  expect(rows[1]?.textContent).toContain("langgraph-api is installed");
  expect(rows[1]?.textContent).toContain("fix: uninstall the distribution named <b>langgraph-api</b>");
  expect(container.querySelector("b")).toBeNull();
});

test("no acceptance yet reads not started, with the reason", async () => {
  mockApi({
    [ROUTE]: () =>
      json(
        executorStatus({
          setting: "python",
          new_admissions: "python",
          reason: "langgraph unavailable: not started",
          acceptance: [],
        }),
      ),
  });
  renderPage(<ExecutorSettings />);
  const section = await screen.findByRole("region", { name: /workflow executor/i });
  expect(within(section).getByText(/not started/i, { selector: ".acceptance-status" })).toBeInTheDocument();
  expect(section.textContent).toContain("langgraph unavailable: not started");
  expect(within(section).queryByRole("table")).toBeNull();
});

test("the table is cards on a phone: explicit roles and data-labels", async () => {
  mockApi({ [ROUTE]: () => json(executorStatus({ acceptance: [check({ ok: false, fix: "fix it" })] })) });
  renderPage(<ExecutorSettings />);
  const table = await screen.findByRole("table", { name: /acceptance/i });
  expect(table).toHaveClass("accounts");
  for (const label of ["Check", "Result", "Detail"]) {
    expect(within(table).getAllByRole("columnheader", { name: label })).toHaveLength(1);
  }
  const cell = within(table).getAllByRole("cell")[0];
  expect(cell).toHaveAttribute("data-label", "Check");
});

test("the saves file size is shown when the server sends it", async () => {
  mockApi({ [ROUTE]: () => json(executorStatus({ saves_bytes: 2048 })) });
  renderPage(<ExecutorSettings />);
  expect(await screen.findByText(/2\.0 KiB/)).toBeInTheDocument();
});

test("a server without /api/executor shows nothing", async () => {
  const calls = mockApi({});
  const { container } = renderPage(<ExecutorSettings />);
  await new Promise((r) => setTimeout(r, 30));
  expect(calls.some((c) => c.path === "/api/executor")).toBe(true);
  expect(container.querySelector("section")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

test("any other failure says so", async () => {
  mockApi({ [ROUTE]: () => json({ detail: "boom" }, 500) });
  renderPage(<ExecutorSettings />);
  expect(await screen.findByRole("alert")).toHaveTextContent("boom");
});

test("it is read-only", async () => {
  mockApi({ [ROUTE]: () => json(executorStatus()) });
  renderPage(<ExecutorSettings />);
  const section = await screen.findByRole("region", { name: /workflow executor/i });
  expect(within(section).queryAllByRole("button")).toHaveLength(0);
});

test("an answer with fields missing renders what it has", async () => {
  mockApi({ [ROUTE]: () => json({ setting: "python" }) });
  renderPage(<ExecutorSettings />);
  const section = await screen.findByRole("region", { name: /workflow executor/i });
  expect(section.textContent).toContain("python");
  expect(screen.queryByRole("alert")).toBeNull();
});

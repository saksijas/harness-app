/*
 * M5 Task 11 failure modes for the graph panel (written first):
 * 1. A Python delivery gets a panel, or a /graph request (it has no graph).
 * 2. The panel asks for the graph before it is opened, or on every render, or
 *    twice for one opening, or while it is closed.
 * 3. The current node is not marked (aria-current="step"), or two nodes are.
 * 4. A waiting question has no link, or the link goes somewhere else than
 *    /questions/<id>; the wait's reason is lost.
 * 5. A terminal workflow shows a live node instead of "finished".
 * 6. The history shows more than the last ten points, or the oldest first.
 * 7. On a phone the panel scrolls sideways or the list is not a vertical
 *    stack; a long id (a step, a graph save) widens the page. The classes are
 *    asserted here, the stylesheet rules in m5Styles.test.ts; the real width
 *    check is Task 16's.
 * 8. A failing /graph request blanks the delivery page instead of saying so
 *    inside the panel.
 * 9. A node name, reason or id from the API becomes markup.
 * 10. A server answer with fields missing (older or newer) throws.
 */
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import type { GraphPoint } from "../api/types";
import { executor, graph } from "../test/m5Fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import { GraphPanel } from "./GraphPanel";

const GRAPH = "GET /api/workflows/wf_1/graph";
const graphCalls = (calls: { method: string; path: string }[]) =>
  calls.filter((c) => c.path.endsWith("/graph"));
const open = async () => {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /graph/i }));
  return user;
};
const current = (c: HTMLElement) => c.querySelectorAll('[aria-current="step"]');

test("a Python delivery has no panel and makes no graph request", async () => {
  const calls = mockApi({ [GRAPH]: () => json(graph()) });
  const { container } = renderPage(
    <GraphPanel workflowId="wf_1" executor={executor({ name: "python", version: null })} />,
  );
  expect(container.querySelector(".graph-panel")).toBeNull();
  expect(screen.queryByRole("button", { name: /graph/i })).toBeNull();
  await new Promise((r) => setTimeout(r, 20));
  expect(graphCalls(calls)).toHaveLength(0);
});

test("an older server (no executor) has no panel", () => {
  const calls = mockApi({ [GRAPH]: () => json(graph()) });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={undefined} />);
  expect(container.querySelector(".graph-panel")).toBeNull();
  expect(graphCalls(calls)).toHaveLength(0);
});

test("collapsed by default; one request per opening, none while closed", async () => {
  const calls = mockApi({ [GRAPH]: () => json(graph()) });
  renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  const button = screen.getByRole("button", { name: /graph/i });
  expect(button).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("list", { name: /graph nodes/i })).toBeNull();
  await new Promise((r) => setTimeout(r, 20));
  expect(graphCalls(calls)).toHaveLength(0);
  const user = await open();
  expect(await screen.findByRole("list", { name: /graph nodes/i })).toBeInTheDocument();
  expect(button).toHaveAttribute("aria-expanded", "true");
  expect(graphCalls(calls)).toHaveLength(1);
  await user.click(button);
  expect(screen.queryByRole("list", { name: /graph nodes/i })).toBeNull();
  expect(graphCalls(calls)).toHaveLength(1);
  // Opening it again is a new opening: it asks again (the position moves).
  await user.click(button);
  await screen.findByRole("list", { name: /graph nodes/i });
  expect(graphCalls(calls)).toHaveLength(2);
});

test("the phases are in recipe order and only the current node is highlighted", async () => {
  mockApi({ [GRAPH]: () => json(graph({ position: executor({ node: "review", next: ["publish"] }) })) });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  const list = await screen.findByRole("list", { name: /graph nodes/i });
  const names = within(list)
    .getAllByRole("listitem")
    .map((li) => li.querySelector(".node-name")?.textContent);
  expect(names).toEqual([
    "plan",
    "plan_gate",
    "build",
    "freeze",
    "validate",
    "review",
    "publish",
    "await_outcome",
    "failure",
    "finish",
    "close",
  ]);
  const marked = current(container);
  expect(marked).toHaveLength(1);
  expect(marked[0]?.querySelector(".node-name")?.textContent).toBe("review");
  expect(marked[0]?.textContent).toContain("next: publish");
});

test("a workflow waiting at await_outcome shows its reason and a link to its question", async () => {
  mockApi({
    [GRAPH]: () =>
      json(
        graph({
          position: executor({
            node: "await_outcome",
            waiting_on: { reason: "waiting for the plan approval", step_id: "st_gate", question_id: "q_9" },
          }),
        }),
      ),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  const marked = current(container);
  expect(marked).toHaveLength(1);
  expect(marked[0]?.querySelector(".node-name")?.textContent).toBe("await_outcome");
  expect(marked[0]?.textContent).toContain("waiting for the plan approval");
  const link = within(marked[0] as HTMLElement).getByRole("link", { name: /question/i });
  expect(link).toHaveAttribute("href", "/questions/q_9");
});

test("a wait away from await_outcome (an unavailable executor) is shown above the list", async () => {
  mockApi({
    [GRAPH]: () =>
      json(
        graph({
          position: executor({
            available: false,
            node: "build",
            waiting_on: { reason: "the langgraph executor is not available: not started", step_id: null, question_id: null },
          }),
        }),
      ),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  expect(screen.getByText(/not available: not started/)).toBeInTheDocument();
  const await_ = [...container.querySelectorAll("li")].find((li) => li.textContent?.includes("await_outcome"));
  expect(await_?.textContent).not.toContain("not available");
});

test("a terminal workflow highlights finished, not a node", async () => {
  mockApi({ [GRAPH]: () => json(graph({ position: executor({ node: "__end__" }) })) });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor({ node: "__end__" })} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  const marked = current(container);
  expect(marked).toHaveLength(1);
  expect(marked[0]?.textContent).toMatch(/finished/);
});

test("the history shows the newest ten points, newest first", async () => {
  const history: GraphPoint[] = Array.from({ length: 14 }, (_, i) => ({
    node: i % 2 ? "build" : "review",
    step_id: `st_${String(i).padStart(2, "0")}`,
    save_id: `sv_${String(i).padStart(2, "0")}`,
    next: [],
  }));
  mockApi({ [GRAPH]: () => json(graph({ history })) });
  renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  const list = await screen.findByRole("list", { name: /recent graph saves/i });
  const items = within(list).getAllByRole("listitem");
  expect(items).toHaveLength(10);
  expect(items[0]?.textContent).toContain("st_00");
  expect(items[9]?.textContent).toContain("st_09");
  expect(list.textContent).not.toContain("st_10");
});

test("no history says so", async () => {
  mockApi({ [GRAPH]: () => json(graph({ history: [] })) });
  renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  expect(await screen.findByText(/no graph saves yet/i)).toBeInTheDocument();
});

test("on a phone the nodes are one vertical stack; long ids wrap", async () => {
  const long = `st_${"x".repeat(120)}`;
  mockApi({
    [GRAPH]: () =>
      json(graph({ history: [{ node: "build", step_id: long, save_id: `sv_${"y".repeat(120)}`, next: [] }] })),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  const list = await screen.findByRole("list", { name: /graph nodes/i });
  expect(list).toHaveClass("graph-nodes", "stacked");
  expect(container.querySelector(".graph-panel")).not.toBeNull();
  expect(screen.getByText(new RegExp(long))).toHaveClass("wrap");
});

test("a failing graph request says so inside the panel", async () => {
  mockApi({ [GRAPH]: () => json({ detail: "delivery workflows are not running" }, 409) });
  renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  expect(await screen.findByRole("alert")).toHaveTextContent("delivery workflows are not running");
});

test("API values are text, never markup", async () => {
  const hostile = "<img src=x onerror=alert(1)>";
  mockApi({
    [GRAPH]: () =>
      json(
        graph({
          nodes: [{ name: hostile, kind: "phase", edges: [] }],
          position: executor({
            node: hostile,
            next: [hostile],
            waiting_on: { reason: hostile, step_id: hostile, question_id: null },
          }),
          history: [{ node: hostile, step_id: hostile, save_id: hostile, next: [hostile] }],
        }),
      ),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await waitFor(() => expect(container.textContent).toContain(hostile));
  expect(container.querySelector("img")).toBeNull();
});

test("an answer with fields missing renders what it has", async () => {
  mockApi({ [GRAPH]: () => json({ graph: "deliver/1", position: { name: "langgraph" } }) });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await waitFor(() => expect(container.querySelector(".graph-body")).not.toBeNull());
  expect(screen.queryByRole("alert")).toBeNull();
});

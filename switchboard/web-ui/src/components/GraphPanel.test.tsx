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
 *
 * M5 final fix C (product review), failure modes written first:
 * 11. The panel repeats the wait ("Waiting: agent working") that the
 *    timeline's own line (and, before this fix, the chip) already shows: it
 *    keeps only the "Open the question" link, and only when there is one. An
 *    unavailable executor's reason is the exception: it stays, with a short
 *    "see switchboard doctor" hint, unless the server's reason already says
 *    "doctor" (then it is read twice).
 * 12. The current node names itself as next ("await_outcome next:
 *    await_outcome"); a next that differs, or a list where only some entries
 *    equal the current node, loses entries it should keep.
 * 13. A graph save shows a full 36-character UUID on a phone, with no way to
 *    get it (the title keeps it); the step id is lost; a time the API never
 *    sends is invented.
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

// M5 final fix C: the panel keeps the link, not the reason (the timeline's line has it).
test("a workflow waiting at await_outcome links to its question and does not repeat the wait", async () => {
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
  expect(marked[0]?.textContent).not.toContain("waiting for the plan approval");
  expect(container.textContent).not.toContain("waiting for the plan approval");
  const link = within(marked[0] as HTMLElement).getByRole("link", { name: "Open the question" });
  expect(link).toHaveAttribute("href", "/questions/q_9");
});

test("a wait with no question adds nothing to the panel (no 'Waiting: agent working')", async () => {
  mockApi({
    [GRAPH]: () =>
      json(
        graph({
          position: executor({
            node: "await_outcome",
            waiting_on: { reason: "agent working", step_id: "st_5", question_id: null },
          }),
        }),
      ),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  expect(container.textContent).not.toContain("agent working");
  expect(container.textContent).not.toMatch(/waiting:/i);
  expect(screen.queryByRole("link")).toBeNull();
  expect(container.querySelector(".waiting")).toBeNull();
});

test("a question link away from await_outcome stays above the list", async () => {
  mockApi({
    [GRAPH]: () =>
      json(
        graph({
          position: executor({
            node: "plan_gate",
            waiting_on: { reason: "plan approval", step_id: "st_1", question_id: "q_2" },
          }),
        }),
      ),
  });
  renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  expect(screen.getByRole("link", { name: "Open the question" })).toHaveAttribute("href", "/questions/q_2");
});
// end M5 final fix C

// M5 final fix C
test("an unavailable executor keeps its reason in the panel and adds a doctor hint", async () => {
  mockApi({
    [GRAPH]: () =>
      json(
        graph({
          position: executor({
            available: false,
            node: "build",
            waiting_on: {
              reason: "the langgraph executor is not available: not started",
              step_id: null,
              question_id: null,
            },
          }),
        }),
      ),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  expect(container.textContent).toContain("the langgraph executor is not available: not started");
  expect(container.textContent).toMatch(/switchboard doctor/);
  expect(container.querySelectorAll(".doctor-hint")).toHaveLength(1);
});

test("a reason that already says doctor is not given a second hint", async () => {
  const reason = "the LangGraph executor is unavailable: pins failed; see `switchboard doctor` (executor)";
  mockApi({
    [GRAPH]: () =>
      json(
        graph({
          position: executor({
            available: false,
            node: "build",
            waiting_on: { reason, step_id: null, question_id: null },
          }),
        }),
      ),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  expect(container.textContent).toContain(reason);
  expect(container.textContent?.match(/doctor/g)).toHaveLength(1);
  expect(container.querySelector(".doctor-hint")).toBeNull();
});

test("an available executor gets no doctor hint", async () => {
  mockApi({ [GRAPH]: () => json(graph()) });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  expect(container.textContent).not.toMatch(/doctor/i);
});

test("an unavailable executor with no reason still gets the doctor hint", async () => {
  mockApi({
    [GRAPH]: () => json(graph({ position: executor({ available: false, waiting_on: null }) })),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  expect(container.querySelectorAll(".doctor-hint")).toHaveLength(1);
});

test("the current node is never listed as its own next", async () => {
  mockApi({
    [GRAPH]: () => json(graph({ position: executor({ node: "await_outcome", next: ["await_outcome"] }) })),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  const marked = current(container);
  expect(marked).toHaveLength(1);
  expect(marked[0]?.textContent).not.toMatch(/next:/);
});

test("a next that differs from the current node stays; only the self entry goes", async () => {
  mockApi({
    [GRAPH]: () =>
      json(graph({ position: executor({ node: "await_outcome", next: ["await_outcome", "review"] }) })),
  });
  const { container } = renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  await screen.findByRole("list", { name: /graph nodes/i });
  expect(current(container)[0]?.textContent).toContain("next: review");
  expect(current(container)[0]?.textContent).not.toContain("await_outcome, ");
  expect(current(container)[0]?.textContent).not.toMatch(/next: await_outcome/);
});

test("a graph save shows eight characters of its id, its step and no time", async () => {
  const save = "1f0abcde-1234-5678-9abc-def012345678";
  mockApi({
    [GRAPH]: () =>
      json(graph({ history: [{ node: "review", step_id: "st5", save_id: save, next: ["publish"] }] })),
  });
  renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  const list = await screen.findByRole("list", { name: /recent graph saves/i });
  const row = within(list).getByRole("listitem");
  expect(row.textContent).toBe("review · st5 · 1f0abcde");
  expect(row.textContent).not.toContain(save);
  expect(row.textContent).not.toMatch(/ago|\d:\d\d|UTC|T\d\d/);
  // The whole id is one hover away, for anyone who needs to quote it.
  expect(row.querySelector(`[title="${save}"]`)).not.toBeNull();
});

test("a save without a step or an id shows what it has", async () => {
  mockApi({
    [GRAPH]: () =>
      json(
        graph({
          history: [
            { node: "build", step_id: null, save_id: "1f0abcde-1234", next: [] },
            { node: "plan", step_id: "st1", save_id: null, next: [] },
          ],
        }),
      ),
  });
  renderPage(<GraphPanel workflowId="wf_1" executor={executor()} />);
  await open();
  const list = await screen.findByRole("list", { name: /recent graph saves/i });
  const rows = within(list).getAllByRole("listitem");
  expect(rows[0]?.textContent).toBe("build · 1f0abcde");
  expect(rows[1]?.textContent).toBe("plan · st1");
});
// end M5 final fix C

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

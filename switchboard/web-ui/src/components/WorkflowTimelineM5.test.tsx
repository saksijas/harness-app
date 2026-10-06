/*
 * M5 Task 11 failure modes for the executor on the delivery timeline:
 * 1. A Python delivery shows anything but "Python" in the header, or its page
 *    makes a /graph request.
 * 2. A LangGraph delivery's chip is missing from the header, or the graph
 *    panel is open (and has requested the graph) before the operator opens it.
 * 3. An older server (no `executor` on the delivery) shows a chip, a panel or
 *    an error: the header must read as it did in M4.
 * 4. The chip's waiting reason contradicts the timeline's own waiting line
 *    (the chip says what the executor says, the line what the engine says;
 *    both stay).
 */
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { delivery, step, task } from "../test/fixtures";
import { executor, graph } from "../test/m5Fixtures";
import { json, mockApi, renderPage } from "../test/utils";
import type { Delivery } from "../api/types";
import { WorkflowTimeline } from "./WorkflowTimeline";

function show(d: Delivery) {
  const calls = mockApi({
    "GET /api/workflows/wf_1/candidates": () => json([]),
    "GET /api/workflows/wf_1/graph": () => json(graph()),
  });
  const view = renderPage(
    <WorkflowTimeline task={{ ...task(), runs: [], events: [], delivery: d }} delivery={d} />,
  );
  return { calls, ...view };
}
const graphCalls = (calls: { path: string }[]) => calls.filter((c) => c.path.endsWith("/graph"));

test("a Python delivery reads Python and makes no graph request", async () => {
  const { calls } = show(delivery({ executor: executor({ name: "python", version: null }) }));
  expect(await screen.findByText("Python")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /graph/i })).toBeNull();
  await new Promise((r) => setTimeout(r, 20));
  expect(graphCalls(calls)).toHaveLength(0);
});

test("a LangGraph delivery has the chip in its header and a collapsed panel", async () => {
  const { calls } = show(
    delivery({
      executor: executor({
        node: "review",
        waiting_on: { reason: "agent working", step_id: "st_1", question_id: null },
      }),
    }),
  );
  const heading = await screen.findByRole("heading", { name: /delivery/i });
  const chip = await screen.findByText("LangGraph · deliver/1 · at review · waiting: agent working");
  expect(heading.closest("section")).toContainElement(chip);
  const button = screen.getByRole("button", { name: /graph/i });
  expect(button).toHaveAttribute("aria-expanded", "false");
  await new Promise((r) => setTimeout(r, 20));
  expect(graphCalls(calls)).toHaveLength(0);
  await userEvent.setup().click(button);
  expect(await screen.findByRole("list", { name: /graph nodes/i })).toBeInTheDocument();
  expect(graphCalls(calls)).toHaveLength(1);
});

test("an older server sends no executor: the header is M4's", async () => {
  const { calls, container } = show(delivery({ executor: undefined }));
  await screen.findByRole("heading", { name: /delivery/i });
  expect(container.querySelector(".executor-chip")).toBeNull();
  expect(screen.queryByRole("button", { name: /graph/i })).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(graphCalls(calls)).toHaveLength(0);
});

test("the timeline's own waiting line stays beside the chip", async () => {
  show(
    delivery({
      open_step: step({ id: "st_gate", kind: "plan_gate", state: "running" }),
      waiting_reason: "waiting for your plan decision",
      executor: executor({
        node: "await_outcome",
        waiting_on: { reason: "plan approval", step_id: "st_gate", question_id: "q_1" },
      }),
    }),
  );
  expect(await screen.findByText("Waiting: waiting for your plan decision")).toBeInTheDocument();
  expect(screen.getByText(/waiting: plan approval/)).toBeInTheDocument();
});

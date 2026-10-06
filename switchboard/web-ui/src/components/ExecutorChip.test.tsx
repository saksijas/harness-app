/*
 * M5 Task 11 failure modes for the executor chip (written first):
 * 1. A Python delivery reads as anything but "Python" (and asks for a graph).
 * 2. A LangGraph delivery hides its graph version or node. (M5 final fix C: its
 *    waiting reason is the timeline's line, not the chip's.)
 * 3. A terminal workflow (node "__end__") still reads as at a node or
 *    waiting, instead of "finished".
 * 4. `diverged > 0` (the graph save and Core disagreed) shows no warning or no
 *    count; `diverged: 0` shows one anyway.
 * 5. An unavailable executor shows no reason, or does not read as red.
 * 6. An older server sends no `executor`: the page shows a chip or an error
 *    instead of nothing. A partial payload (fields missing) must not throw.
 * 7. A node, version or reason from the API becomes markup.
 *
 * M5 final fix C (product review), failure modes written first:
 * 8. The unavailable chip repeats itself ("LangGraph unavailable: the
 *    langgraph executor is not available: ..."): it reads "LangGraph
 *    unavailable", and the reason (without that prefix) is its title. A reason
 *    in another wording (group B's "...; see `switchboard doctor` (executor)")
 *    is the title whole.
 * 9. A Python delivery admitted because LangGraph's acceptance failed reads as
 *    a plain "Python": nothing says it fell back, or the tooltip is missing.
 *    One the operator chose ("setting"), or a legacy row (no reason,
 *    "default"), is shown as a fallback by mistake.
 * 10. The chip repeats "waiting: agent working" (the timeline's own line says
 *    it already), or shows the jargon "at await_outcome" instead of "waiting
 *    for an outcome", or "__end__" instead of "finished".
 */
import { render } from "@testing-library/react";
import { expect, test } from "vitest";
import { executor } from "../test/m5Fixtures";
import { ExecutorChip } from "./ExecutorChip";

const text = (c: HTMLElement) => c.textContent?.replace(/\s+/g, " ").trim();

test("a Python delivery reads Python", () => {
  const { container } = render(<ExecutorChip executor={executor({ name: "python", version: null })} />);
  expect(text(container)).toBe("Python");
});

// M5 final fix C: the wait is the timeline's line, not the chip's.
test("a LangGraph delivery names its graph and node, not its wait", () => {
  const { container } = render(
    <ExecutorChip
      executor={executor({
        node: "review",
        waiting_on: { reason: "agent working", step_id: "st_1", question_id: null },
      })}
    />,
  );
  expect(text(container)).toBe("LangGraph · deliver/1 · at review");
  expect(container.textContent).not.toContain("agent working");
});

// M5 final fix C
test("a graph paused at await_outcome reads waiting for an outcome, whatever it waits for", () => {
  const { container } = render(
    <ExecutorChip
      executor={executor({
        node: "await_outcome",
        waiting_on: { reason: "agent working", step_id: "st_1", question_id: null },
      })}
    />,
  );
  expect(text(container)).toBe("LangGraph · deliver/1 · waiting for an outcome");
  expect(container.textContent).not.toContain("await_outcome");
  expect(container.textContent).not.toContain("agent working");
});
// end M5 final fix C

test("a LangGraph delivery that has not run yet names only its graph", () => {
  const { container } = render(<ExecutorChip executor={executor({ node: null })} />);
  expect(text(container)).toBe("LangGraph · deliver/1");
});

test("a terminal workflow reads finished, never waiting", () => {
  const { container } = render(
    <ExecutorChip
      executor={executor({
        node: "__end__",
        waiting_on: { reason: "stale wait", step_id: null, question_id: null },
      })}
    />,
  );
  expect(text(container)).toBe("LangGraph · deliver/1 · finished");
  expect(container.textContent).not.toContain("__end__"); // M5 final fix C
});

test("diverged shows an amber warning with its count; zero shows none", () => {
  const { container, rerender } = render(<ExecutorChip executor={executor({ diverged: 2 })} />);
  const warn = container.querySelector(".executor-diverged");
  expect(warn).not.toBeNull();
  expect(warn?.textContent).toContain("diverged");
  expect(warn?.textContent).toContain("2");
  expect(warn?.getAttribute("title")).toMatch(/Core was followed/);
  rerender(<ExecutorChip executor={executor({ diverged: 0 })} />);
  expect(container.querySelector(".executor-diverged")).toBeNull();
});

// M5 final fix C: the chip says it once; the reason, without that prefix, is the title.
test("an unavailable executor is red, reads once, and has its reason as the title", () => {
  const reason = "the langgraph executor is not available: not started";
  const { container } = render(
    <ExecutorChip
      executor={executor({
        available: false,
        node: null,
        waiting_on: { reason, step_id: null, question_id: null },
      })}
    />,
  );
  expect(text(container)).toBe("LangGraph unavailable");
  const chip = container.querySelector(".danger");
  expect(chip).not.toBeNull();
  expect(chip?.getAttribute("title")).toBe("not started");
});

test("an unavailable reason in the new wording is the title whole (after its prefix)", () => {
  const reason =
    "the LangGraph executor is unavailable: the pins check failed; see `switchboard doctor` (executor)";
  const { container } = render(
    <ExecutorChip
      executor={executor({
        available: false,
        waiting_on: { reason, step_id: null, question_id: null },
      })}
    />,
  );
  expect(text(container)).toBe("LangGraph unavailable");
  expect(container.querySelector(".danger")?.getAttribute("title")).toBe(
    "the pins check failed; see `switchboard doctor` (executor)",
  );
});

test("an unavailable reason in an unknown wording is the title as sent", () => {
  const reason = "graph deliver/9 is not in this daemon";
  const { container } = render(
    <ExecutorChip
      executor={executor({ available: false, waiting_on: { reason, step_id: null, question_id: null } })}
    />,
  );
  expect(container.querySelector(".danger")?.getAttribute("title")).toBe(reason);
});

test("an unavailable reason is never markup, in the title or anywhere", () => {
  const hostile = "<img src=x onerror=alert(1)>";
  const { container } = render(
    <ExecutorChip
      executor={executor({
        available: false,
        waiting_on: { reason: hostile, step_id: null, question_id: null },
      })}
    />,
  );
  expect(container.querySelector("img")).toBeNull();
  expect(container.querySelector(".danger")?.getAttribute("title")).toBe(hostile);
});
// end M5 final fix C

test("an unavailable executor with no reason still says it is unavailable", () => {
  const { container } = render(<ExecutorChip executor={executor({ available: false, waiting_on: null })} />);
  expect(text(container)).toBe("LangGraph unavailable");
  expect(container.querySelector(".danger")?.hasAttribute("title")).toBe(false); // M5 final fix C
});

test("a finished workflow does not read unavailable (nothing is waiting on the executor)", () => {
  const { container } = render(
    <ExecutorChip executor={executor({ available: false, node: "__end__", waiting_on: null })} />,
  );
  expect(text(container)).toBe("LangGraph · deliver/1 · finished");
});

test("an older server sends no executor: nothing renders", () => {
  const { container, rerender } = render(<ExecutorChip executor={undefined} />);
  expect(container).toBeEmptyDOMElement();
  rerender(<ExecutorChip executor={null} />);
  expect(container).toBeEmptyDOMElement();
});

test("a partial payload does not throw", () => {
  const partial = { name: "langgraph" } as unknown as Parameters<typeof ExecutorChip>[0]["executor"];
  const { container } = render(<ExecutorChip executor={partial} />);
  expect(text(container)).toBe("LangGraph");
});

test("API values are text, never markup", () => {
  const hostile = "<img src=x onerror=alert(1)><script>alert(1)</script>";
  const { container } = render(
    <ExecutorChip
      executor={executor({
        version: hostile,
        node: hostile,
        waiting_on: { reason: hostile, step_id: null, question_id: null },
      })}
    />,
  );
  expect(container.querySelector("img, script")).toBeNull();
  expect(container.textContent).toContain(hostile);
  // M5 final fix C: a node that is no known name is shown as sent.
  expect(container.textContent).toContain(`at ${hostile}`);
});

// M5 final fix C: the Python fallback is visible on the chip (product P2-4).
test("a Python delivery admitted because LangGraph was unavailable says so, with a tooltip", () => {
  const reason = "langgraph unavailable: not started";
  const { container } = render(
    <ExecutorChip executor={executor({ name: "python", version: null, reason })} />,
  );
  const chip = container.querySelector(".executor-chip");
  expect(text(container)).toBe("Python (fallback)");
  expect(chip?.className).toContain("executor-fallback");
  expect(chip?.getAttribute("title")).toBe("Python (LangGraph unavailable at admission): not started");
});

test("the fallback tooltip follows the server's wording, whatever it is", () => {
  const reason = "the LangGraph executor is unavailable: pins failed; see `switchboard doctor` (executor)";
  const { container } = render(
    <ExecutorChip executor={executor({ name: "python", version: null, reason })} />,
  );
  expect(text(container)).toBe("Python (fallback)");
  expect(container.querySelector(".executor-chip")?.getAttribute("title")).toBe(
    "Python (LangGraph unavailable at admission): pins failed; see `switchboard doctor` (executor)",
  );
  const noGraph = render(
    <ExecutorChip
      executor={executor({ name: "python", version: null, reason: "langgraph has no graph for deliver" })}
    />,
  );
  expect(noGraph.container.querySelector(".executor-chip")?.getAttribute("title")).toBe(
    "Python (LangGraph unavailable at admission): langgraph has no graph for deliver",
  );
});

test("a Python delivery the operator chose, or a legacy row, is a plain Python", () => {
  for (const reason of [
    "setting",
    "default",
    "delivery.executor is python",
    "delivery.executor is langgraph",
    "",
    null,
    undefined,
  ]) {
    const { container, unmount } = render(
      <ExecutorChip executor={executor({ name: "python", version: null, reason })} />,
    );
    expect(text(container), String(reason)).toBe("Python");
    expect(container.querySelector(".executor-chip")?.hasAttribute("title")).toBe(false);
    expect(container.querySelector(".executor-fallback")).toBeNull();
    unmount();
  }
});

test("a fallback reason from the API is text, never markup", () => {
  const hostile = "langgraph unavailable: <img src=x onerror=alert(1)>";
  const { container } = render(
    <ExecutorChip executor={executor({ name: "python", version: null, reason: hostile })} />,
  );
  expect(container.querySelector("img")).toBeNull();
  expect(container.textContent).toBe("Python (fallback)");
});
// end M5 final fix C

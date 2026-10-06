/*
 * M5 Task 11 failure modes for the executor chip (written first):
 * 1. A Python delivery reads as anything but "Python" (and asks for a graph).
 * 2. A LangGraph delivery hides its graph version, node or waiting reason.
 * 3. A terminal workflow (node "__end__") still reads as at a node or
 *    waiting, instead of "finished".
 * 4. `diverged > 0` (the graph save and Core disagreed) shows no warning or no
 *    count; `diverged: 0` shows one anyway.
 * 5. An unavailable executor shows no reason, or does not read as red.
 * 6. An older server sends no `executor`: the page shows a chip or an error
 *    instead of nothing. A partial payload (fields missing) must not throw.
 * 7. A node, version or reason from the API becomes markup.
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

test("a LangGraph delivery names its graph, node and waiting reason", () => {
  const { container } = render(
    <ExecutorChip
      executor={executor({
        node: "review",
        waiting_on: { reason: "agent working", step_id: "st_1", question_id: null },
      })}
    />,
  );
  expect(text(container)).toBe("LangGraph · deliver/1 · at review · waiting: agent working");
});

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

test("an unavailable executor is red and says why", () => {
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
  expect(text(container)).toBe(`LangGraph unavailable: ${reason}`);
  expect(container.querySelector(".danger")).not.toBeNull();
});

test("an unavailable executor with no reason still says it is unavailable", () => {
  const { container } = render(<ExecutorChip executor={executor({ available: false, waiting_on: null })} />);
  expect(text(container)).toBe("LangGraph unavailable");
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
});

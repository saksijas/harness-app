import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { expect, test } from "vitest";
import { activeRun, event } from "../test/fixtures";
import { sortAgents } from "../lib/plainActivity";
import { AgentsPanel } from "./AgentsPanel";

const tool = (name: string, summary = "") => event({ kind: "run.tool", data: { tool: name, summary } });

function show(runs: ReturnType<typeof activeRun>[], selected = -1) {
  return render(
    <MemoryRouter>
      <AgentsPanel runs={sortAgents(runs)} selected={selected} />
    </MemoryRouter>,
  );
}

// Failure modes: raw grep/summary visible; agent HTML becomes an element;
// "question waiting" has no link or does not stand out; empty list silent.

test("a row shows title, role, account, status chip, plain activity and links", () => {
  show([
    activeRun({
      id: "r_1",
      task_id: "t_1",
      title: "Fix the README",
      role: "builder",
      account: "work",
      status: "running",
      latest: tool("Bash", "grep -rn token ."),
    }),
  ]);
  const row = screen.getByRole("listitem");
  expect(within(row).getByRole("link", { name: "Fix the README" })).toHaveAttribute("href", "/runs/r_1");
  expect(within(row).getByRole("link", { name: "Task" })).toHaveAttribute("href", "/tasks/t_1");
  expect(row).toHaveTextContent("builder");
  expect(row).toHaveTextContent("work");
  expect(row).toHaveTextContent("working");
  expect(screen.getByLabelText("Latest activity of Fix the README")).toHaveTextContent("Running a command");
  expect(row).not.toHaveTextContent("grep");
});

test("a waiting run is first, highlighted and links to its approval", () => {
  show([
    activeRun({ id: "r_a", title: "Calm", status: "running" }),
    activeRun({ id: "r_b", title: "Stuck", status: "waiting", pending_question_id: "q_9" }),
  ]);
  const rows = screen.getAllByRole("listitem");
  expect(rows[0]).toHaveTextContent("Stuck");
  expect(rows[0]).toHaveClass("needs-you");
  expect(rows[0]).toHaveTextContent("waiting on you");
  expect(within(rows[0]!).getByRole("link", { name: "Review and approve" })).toHaveAttribute(
    "href",
    "/questions/q_9",
  );
  expect(rows[1]!).not.toHaveClass("needs-you");
});

test("hostile agent text renders as text, not elements", () => {
  const { container } = show([
    activeRun({
      title: "<img src=x onerror=alert(1)>",
      role: "<b>x</b>",
      latest: event({ kind: "run.message", data: { text: "<img src=x onerror=alert(2)> hi" } }),
    }),
  ]);
  expect(container.querySelector("img, b, script")).toBeNull();
  expect(container).toHaveTextContent("<img src=x onerror=alert(2)> hi");
});

test("the selected row is marked; no agents says so", () => {
  const { container, rerender } = show([activeRun({ id: "a" }), activeRun({ id: "b" })], 1);
  expect(container.querySelectorAll("li")[1]).toHaveClass("selected");
  rerender(
    <MemoryRouter>
      <AgentsPanel runs={[]} selected={-1} />
    </MemoryRouter>,
  );
  expect(screen.getByText("No agents running.")).toBeInTheDocument();
});

test("a run with no event yet says what its status means", () => {
  show([activeRun({ title: "New", status: "starting", latest: null })]);
  expect(screen.getByLabelText("Latest activity of New")).toHaveTextContent("Starting up");
});

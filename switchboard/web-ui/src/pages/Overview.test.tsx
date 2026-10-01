import { act, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { activeRun, event, overview, task } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { Overview } from "./Overview";

const data = overview({
  runs: [
    activeRun({
      id: "r_1",
      title: "Fix the README",
      latest: event({ kind: "run.tool", data: { tool: "Bash", summary: "npm test" } }),
    }),
    activeRun({ id: "r_2", title: "Add a changelog", status: "waiting", pending_question_id: "q_9" }),
  ],
  queue: [task({ id: "t_a", title: "First" }), task({ id: "t_b", title: "Second" })],
  drafts: [task({ id: "t_d", title: "Someday", status: "draft" })],
  pending_questions: 1,
});

test("shows every agent with its latest activity and waiting questions", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Overview />);
  expect(await screen.findByText("Fix the README")).toBeInTheDocument();
  expect(screen.getByLabelText("Latest activity of Fix the README")).toHaveTextContent(
    "Bash: npm test",
  );
  expect(screen.getByRole("link", { name: "question waiting" })).toHaveAttribute(
    "href",
    "/questions/q_9",
  );
  expect(screen.getByRole("link", { name: "1 pending question" })).toBeInTheDocument();
});

test("live events refresh the overview", async () => {
  const calls = mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Overview />);
  await screen.findByText("Fix the README");
  act(() => latestSource().emit(event({ id: 11, kind: "run.message" })));
  await waitFor(() =>
    expect(calls.filter((c) => c.path === "/api/overview")).toHaveLength(2),
  );
});

test("/ focuses the filter, j/k select, Enter opens the run", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Overview />, { path: "/", route: "/" });
  await screen.findByText("Fix the README");
  await userEvent.keyboard("/");
  expect(screen.getByLabelText("Filter runs")).toHaveFocus();
  await userEvent.keyboard("changelog");
  expect(screen.queryByText("Fix the README")).toBeNull();
  await userEvent.keyboard("{Escape}");
  await userEvent.clear(screen.getByLabelText("Filter runs"));
  screen.getByLabelText("Filter runs").blur();
  await userEvent.keyboard("jk");
  screen.getByRole("button", { name: "Queue" }).focus();
  await userEvent.keyboard("{Enter}"); // activates the focused button instead
  expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
  screen.getByRole("button", { name: "Queue" }).blur();
  await userEvent.keyboard("j{Enter}");
  expect(screen.getByTestId("location")).toHaveTextContent("/runs/r_2");
});

test("reordering the queue posts the new order and shows it at once", async () => {
  let release: () => void = () => {};
  const calls = mockApi({
    "GET /api/overview": () => json(data),
    "POST /api/queue/reorder": () =>
      new Promise((resolve) => {
        release = () => resolve(json({ queue: [data.queue[1], data.queue[0]] }));
      }),
  });
  renderPage(<Overview />);
  await screen.findByText("First");
  await userEvent.click(screen.getByRole("button", { name: "Move Second up" }));
  const queue = screen.getByRole("list", { name: "Queue" });
  expect(queue.textContent?.indexOf("Second")).toBeLessThan(queue.textContent?.indexOf("First") ?? 0);
  expect(calls.find((c) => c.path === "/api/queue/reorder")?.body).toEqual({
    task_ids: ["t_b", "t_a"],
  });
  release();
});

test("a draft can be queued", async () => {
  const calls = mockApi({
    "GET /api/overview": () => json(data),
    "POST /api/tasks/t_d/queue": () => json(task({ id: "t_d", status: "queued" })),
  });
  renderPage(<Overview />);
  await userEvent.click(await screen.findByRole("button", { name: "Queue" }));
  await waitFor(() => expect(calls.some((c) => c.path === "/api/tasks/t_d/queue")).toBe(true));
});

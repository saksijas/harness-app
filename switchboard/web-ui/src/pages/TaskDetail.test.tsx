import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { event, run, task } from "../test/fixtures";
import { json, latestSource, mockApi, renderPage } from "../test/utils";
import { TaskDetail } from "./TaskDetail";

test("runs, timeline and closing with confirmation", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () =>
      json({
        ...task({ status: "active", branch: "sb/t_1" }),
        runs: [run({ status: "idle" })],
        events: [{ at: "2026-10-01T12:00:00+00:00", kind: "task.status", status: "active" }],
      }),
    "POST /api/tasks/t_1/close": () => json(task({ status: "done" })),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  expect(await screen.findByRole("link", { name: "r_1" })).toHaveAttribute("href", "/runs/r_1");
  expect(screen.getByText("task.status → active")).toBeInTheDocument();
  vi.spyOn(window, "confirm").mockReturnValue(true);
  await userEvent.click(screen.getByRole("button", { name: "Done" }));
  await waitFor(() =>
    expect(calls.find((c) => c.method === "POST")?.body).toEqual({ status: "done" }),
  );
});

const detail = {
  ...task({ status: "active", phase: "build", branch: "sb/t_1" }),
  runs: [
    run({ id: "r_2", role: "review", account: "claude-b", branch: "sb/t_1-review", status: "running" }),
    run({ id: "r_1", status: "failed" }),
  ],
  events: [
    { at: "2026-10-01T12:00:00+00:00", kind: "task.created", title: "Fix the README" },
    { at: "2026-10-01T12:01:00+00:00", kind: "task.phase", phase: "build" },
  ],
};

test("each run shows its worker; the newest run's activity is shown", async () => {
  mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "GET /api/runs/r_2/activity": () =>
      json({ events: [event({ id: 3, subject_id: "r_2", data: { text: "Reviewing" } })], next_before: null }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  const runs = await screen.findByRole("list", { name: "Runs" });
  const review = within(runs).getByRole("link", { name: "r_2" }).closest("li") as HTMLElement;
  for (const part of ["review", "claude", "claude-b", "sb/t_1-review", "running"]) {
    expect(within(review).getByText(part, { exact: false })).toBeInTheDocument();
  }
  expect(screen.getByText("phase build")).toBeInTheDocument();
  expect(screen.getByText("task.phase (phase build)")).toBeInTheDocument();
  expect(await screen.findByText("Reviewing")).toBeInTheDocument();
  // Nothing invented for what M4 adds.
  expect(screen.queryByText(/pull request|validation|review findings/i)).toBeNull();
});

test("declining the confirmation closes nothing", async () => {
  const calls = mockApi({ "GET /api/tasks/t_1": () => json(detail) });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("list", { name: "Runs" });
  vi.spyOn(window, "confirm").mockReturnValue(false);
  await userEvent.click(screen.getByRole("button", { name: "Cancel task" }));
  await userEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(calls.some((c) => c.method === "POST")).toBe(false);
});

test("a draft can be queued and the view refreshes", async () => {
  let status = "draft";
  const calls = mockApi({
    "GET /api/tasks/t_1": () => json({ ...task({ status }), runs: [], events: [] }),
    "POST /api/tasks/t_1/queue": () => {
      status = "queued";
      return json(task({ status }));
    },
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await userEvent.click(await screen.findByRole("button", { name: "Queue" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Queue" })).toBeNull());
  expect(calls.filter((c) => c.path === "/api/tasks/t_1/queue")).toHaveLength(1);
  expect(screen.getByText("No runs yet.")).toBeInTheDocument();
});

test("closed tasks offer no actions", async () => {
  mockApi({ "GET /api/tasks/t_1": () => json({ ...task({ status: "done" }), runs: [], events: [] }) });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("heading", { name: "Fix the README" });
  for (const name of ["Queue", "Done", "Cancel task"]) {
    expect(screen.queryByRole("button", { name })).toBeNull();
  }
});

test("run events keep the task view live", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "GET /api/runs/r_2/activity": () => json({ events: [], next_before: null }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("list", { name: "Runs" });
  act(() =>
    latestSource().emit(
      event({ id: 30, subject_id: "r_2", kind: "run.status", data: { status: "idle" } }),
    ),
  );
  await waitFor(() =>
    expect(calls.filter((c) => c.path === "/api/tasks/t_1")).toHaveLength(2),
  );
});

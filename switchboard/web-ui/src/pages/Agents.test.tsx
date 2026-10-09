import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { activeRun, event, overview, run, task } from "../test/fixtures";
import { json, latestSource, mockApi, mockMatchMedia, renderApp, renderPage } from "../test/utils";
import { App } from "../App"; // repolish Task 5
import { Agents } from "./Agents";

const data = overview({
  runs: [
    activeRun({
      id: "r_1",
      title: "Fix the README",
      short_title: "Fix the README",
      latest: event({ kind: "run.tool", data: { tool: "Bash", summary: "npm test" } }),
    }),
    activeRun({ id: "r_2", title: "Add a changelog", short_title: "Add a changelog", status: "waiting", pending_question_id: "q_9" }),
  ],
  queue: [task({ id: "t_a", title: "First", short_title: "First" }), task({ id: "t_b", title: "Second", short_title: "Second" })],
  drafts: [task({ id: "t_d", title: "Someday", short_title: "Someday", status: "draft" })],
  pending_questions: 1,
});

test("shows every agent with its latest activity and waiting questions", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Agents />);
  expect(await screen.findByText("Fix the README")).toBeInTheDocument();
  expect(screen.getByLabelText("Latest activity of Fix the README")).toHaveTextContent(
    "Running a command",
  );
});

test("live events refresh the overview", async () => {
  const calls = mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Agents />);
  await screen.findByText("Fix the README");
  act(() => latestSource().emit(event({ id: 11, kind: "run.message" })));
  await waitFor(() =>
    expect(calls.filter((c) => c.path === "/api/overview")).toHaveLength(2),
  );
});

test("/ focuses the filter, j/k select, Enter opens the run", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  renderPage(<Agents />, { path: "/", route: "/" });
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
  // agents-panel: the run waiting on you sorts first, so row two is r_1.
  await userEvent.keyboard("j{Enter}");
  expect(screen.getByTestId("location")).toHaveTextContent("/runs/r_1");
});

test("Enter with nothing selected opens nothing; no row starts selected", async () => {
  mockApi({ "GET /api/overview": () => json(data) });
  const view = renderPage(<Agents />, { path: "/", route: "/" });
  await screen.findByText("Fix the README");
  expect(view.container.querySelector(".runs li.selected")).toBeNull();
  await userEvent.keyboard("{Enter}");
  expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
  await userEvent.keyboard("j");
  expect(view.container.querySelector(".runs li.selected")).toHaveTextContent("Add a changelog");
  await userEvent.keyboard("{Enter}");
  expect(screen.getByTestId("location")).toHaveTextContent("/runs/r_2");
});

// repolish final fix (B-M5): by its role, never its id
test("an untitled run's activity is labelled by its role", async () => {
  mockApi({
    "GET /api/overview": () => json(overview({ runs: [activeRun({ id: "r_7", title: "", role: "builder" })] })),
  });
  renderPage(<Agents />);
  expect(await screen.findByLabelText("Latest activity of Builder")).toBeInTheDocument();
});
// end repolish final fix

test("reordering the queue posts the new order and shows it at once", async () => {
  let release: () => void = () => {};
  const calls = mockApi({
    "GET /api/overview": () => json(data),
    "POST /api/queue/reorder": () =>
      new Promise((resolve) => {
        release = () => resolve(json({ queue: [data.queue[1], data.queue[0]] }));
      }),
  });
  renderPage(<Agents />);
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
  renderPage(<Agents />);
  await userEvent.click(await screen.findByRole("button", { name: "Queue" }));
  await waitFor(() => expect(calls.some((c) => c.path === "/api/tasks/t_d/queue")).toBe(true));
});

// repolish Task 5
test("sections by status, each run once (repolish Task 5)", async () => {
  renderApp(<App />, {
    route: "/agents",
    overview: {
      runs: [
        activeRun({ id: "r_q", status: "running", pending_question_id: "q_1", title: "Docs PR: fix docs drift (x)", short_title: "Fix docs drift" }),
        activeRun({ id: "r_w", status: "running", title: "Work", short_title: "Work" }),
        activeRun({ id: "r_f", status: "failed", title: "Broke", short_title: "Broke" }),
      ],
      queue: [task({ id: "t_q", status: "queued" })],
      drafts: [],
    },
  });
  const needs = await screen.findByRole("region", { name: "Needs you" });
  expect(within(needs).getAllByRole("listitem")).toHaveLength(2); // the question and the failure
  const working = screen.getByRole("region", { name: "Working" });
  expect(within(working).getAllByRole("listitem")).toHaveLength(1);
  expect(screen.getByRole("region", { name: "Up next" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Drafts" })).toBeNull();
  const link = within(needs).getByRole("link", { name: "Fix docs drift" });
  expect(link).toHaveAttribute("title", "Docs PR: fix docs drift (x)");
  expect(within(needs).getAllByText("Builder")[0]).toBeInTheDocument();
});

test("all empty: one sentence (repolish Task 5)", async () => {
  renderApp(<App />, { route: "/agents", overview: { runs: [], queue: [], drafts: [] } });
  expect(await screen.findByText("Nothing running. Start a task with +.")).toBeInTheDocument();
  // repolish Task 15: the shell's toaster is a "Notifications" region of its own
  expect(within(screen.getByRole("main")).queryByRole("region")).toBeNull();
});

// repolish final fix (B-M2, closes Ruling C10's follow-up): "+" opens the
// sheet in place; dismissing it leaves the operator on Agents, not Chat.
test("the header + opens New task over Agents, and dismissing stays on Agents", async () => {
  const { router } = renderApp(<App />, { route: "/agents", overview: { runs: [], queue: [], drafts: [] } });
  await userEvent.click(await screen.findByRole("button", { name: "New task" }));
  expect(await screen.findByRole("dialog", { name: "New task" })).toBeInTheDocument();
  expect(router.location.pathname).toBe("/agents");
  await userEvent.keyboard("{Escape}");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(router.location.pathname).toBe("/agents");
});
// end repolish final fix

test("the queue sits in the page grid that cannot widen (repolish Task 5)", async () => {
  // jsdom cannot measure: Task 12's Playwright pass measures 390px and 44px taps.
  const { container } = renderApp(<App />, {
    route: "/agents",
    overview: { queue: [task({ id: "t_a" }), task({ id: "t_b" })] },
  });
  const button = (await screen.findAllByRole("button", { name: /Move .* up/ }))[0]!;
  expect(button.closest("ol.queue")).not.toBeNull();
  expect(container.querySelector(".agents-page ol.queue")).not.toBeNull();
});

test("a filter hiding every run says so (repolish Task 5)", async () => {
  renderApp(<App />, { route: "/agents", overview: { runs: [activeRun({ id: "r_1" })] } });
  await userEvent.type(await screen.findByLabelText("Filter runs"), "zzz");
  expect(await screen.findByText("No agents match.")).toBeInTheDocument();
  expect(screen.queryByText(/Nothing running/)).toBeNull();
});

test("Settings links to Agents and personas", async () => {
  mockMatchMedia(false);
  renderApp(<App />, { route: "/settings" });
  expect(await screen.findByRole("link", { name: /Agents . personas/ })).toHaveAttribute(
    "href",
    "/settings/agents",
  );
});

test("Personas shows a Settings back link on phones", async () => {
  mockMatchMedia(false);
  renderApp(<App />, { route: "/settings/agents" });
  expect(await screen.findByRole("heading", { level: 1, name: /Agents . personas/ })).toBeInTheDocument();
  expect(document.querySelector("a.back-link")).toHaveAttribute("href", "/settings");
});
// end repolish Task 5

// repolish Task 16
const rowOf = (name: string) => screen.getByRole("link", { name }).closest("li")!;

test("the row menu moves a task and the first row cannot move to top (repolish Task 16)", async () => {
  let flipped = false; // the server's order after the first reorder
  const calls = mockApi({
    "GET /api/overview": () => json(flipped ? { ...data, queue: [data.queue[1]!, data.queue[0]!] } : data),
    "POST /api/queue/reorder": () => {
      flipped = true;
      return json({ queue: [data.queue[1], data.queue[0]] });
    },
  });
  renderPage(<Agents />);
  await screen.findByText("Second");
  await userEvent.click(within(rowOf("Second")).getByLabelText("Actions for Second"));
  const menu = within(rowOf("Second"));
  expect(menu.getByRole("button", { name: "Move to bottom" })).toBeInTheDocument();
  expect(menu.queryByRole("button", { name: "Start now" })).toBeNull();
  await userEvent.click(menu.getByRole("button", { name: "Move to top" }));
  await waitFor(() =>
    expect(calls.find((c) => c.path === "/api/queue/reorder")?.body).toEqual({ task_ids: ["t_b", "t_a"] }),
  );
  // First row (now "Second"): Move to top is disabled and sends nothing.
  const before = calls.filter((c) => c.path === "/api/queue/reorder").length;
  await waitFor(() =>
    expect(screen.getByRole("list", { name: "Queue" }).querySelector("li")).toHaveTextContent("Second"),
  );
  await userEvent.click(within(rowOf("Second")).getByLabelText("Actions for Second"));
  const top = within(rowOf("Second")).getByRole("button", { name: "Move to top" });
  expect(top).toBeDisabled();
  await userEvent.click(top);
  expect(calls.filter((c) => c.path === "/api/queue/reorder")).toHaveLength(before);
});

test("a long press on the handle drags; a click on it does not open the task (repolish Task 16)", async () => {
  const calls = mockApi({
    "GET /api/overview": () => json(data),
    "POST /api/queue/reorder": () => json({ queue: [data.queue[1], data.queue[0]] }),
  });
  renderPage(<Agents />);
  await screen.findByText("Second");
  const handle = screen.getByRole("button", { name: "Reorder Second" });
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    fireEvent.pointerDown(handle, { clientY: 100, pointerId: 1 });
    act(() => void vi.advanceTimersByTime(310));
    fireEvent.pointerMove(handle, { clientY: 20, pointerId: 1 });
    fireEvent.pointerUp(handle, { clientY: 20, pointerId: 1 });
    fireEvent.click(handle);
  } finally {
    vi.useRealTimers();
  }
  await waitFor(() =>
    expect(calls.find((c) => c.path === "/api/queue/reorder")?.body).toEqual({ task_ids: ["t_b", "t_a"] }),
  );
  expect(calls.filter((c) => c.path === "/api/queue/reorder")).toHaveLength(1);
  // A short press (no 300 ms hold) never drags.
  fireEvent.pointerDown(screen.getByRole("button", { name: "Reorder First" }), { clientY: 100, pointerId: 2 });
  fireEvent.pointerUp(screen.getByRole("button", { name: "Reorder First" }), { clientY: 20, pointerId: 2 });
  expect(calls.filter((c) => c.path === "/api/queue/reorder")).toHaveLength(1);
});

test("Alt+Arrow moves the selected queue row on a laptop, not while typing (repolish Task 16)", async () => {
  mockMatchMedia(true);
  const calls = mockApi({
    "GET /api/overview": () => json(data),
    "POST /api/queue/reorder": () => json({ queue: [data.queue[1], data.queue[0]] }),
  });
  renderPage(<Agents />);
  await screen.findByText("Second");
  await userEvent.click(rowOf("Second"));
  await userEvent.click(screen.getByLabelText("Filter runs"));
  await userEvent.keyboard("{Alt>}{ArrowUp}{/Alt}");
  expect(calls.filter((c) => c.path === "/api/queue/reorder")).toHaveLength(0);
  screen.getByLabelText("Filter runs").blur();
  await userEvent.keyboard("{Alt>}{ArrowUp}{/Alt}");
  await waitFor(() =>
    expect(calls.find((c) => c.path === "/api/queue/reorder")?.body).toEqual({ task_ids: ["t_b", "t_a"] }),
  );
});

test("Done today lists only runs ended since local midnight, collapsed (repolish Task 16)", async () => {
  const midnight = new Date();
  midnight.setHours(0, 0, 0, 0);
  const early = new Date(midnight.getTime() + 10 * 60_000).toISOString();
  const late = new Date(midnight.getTime() - 10 * 60_000).toISOString();
  mockApi({
    "GET /api/overview": () => json(data),
    "GET /api/inbox": () =>
      json({
        questions: [],
        runs: [
          run({ id: "r_today", status: "done", last_activity_at: early }),
          run({ id: "r_yest", status: "done", last_activity_at: late }),
          run({ id: "r_live", status: "running", last_activity_at: early }),
        ],
      }),
  });
  const { container } = renderPage(<Agents />);
  const summary = await screen.findByText("Done today (1)");
  expect(summary.closest("details")).not.toHaveAttribute("open");
  expect(container.querySelectorAll(".done-today li")).toHaveLength(1);
  expect(container.querySelector('.done-today a[href="/runs/r_today"]')).not.toBeNull();
});

test("a quiet run reads Quiet for N min (repolish Task 16)", async () => {
  mockApi({
    "GET /api/overview": () =>
      json(overview({ runs: [activeRun({ id: "r_z", title: "Slow", short_title: "Slow", minutes_since_output: 14 })] })),
  });
  renderPage(<Agents />);
  expect(await screen.findByText(/Quiet for 14 min/)).toBeInTheDocument();
});
// end repolish Task 16

// repolish final fix (B-M5): a run without a title is named by its role, never its id
test("an untitled run reads as its role on Agents", async () => {
  renderApp(<App />, {
    route: "/agents",
    overview: { runs: [activeRun({ id: "r_untitled", title: "", short_title: "", role: "builder" })], queue: [], drafts: [] },
  });
  expect(await screen.findByRole("link", { name: "Builder" })).toBeInTheDocument();
  expect(within(screen.getByRole("main")).queryByText(/r_untitled/)).toBeNull();
});
// end repolish final fix

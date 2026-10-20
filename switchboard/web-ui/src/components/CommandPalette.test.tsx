/*
 * Command palette and keyboard map (repolish Task 25, spec §15.1, §15.2, R14).
 *
 * Failure modes, written before the code:
 * 1. Cmd+K while the composer has focus types a "k" or does nothing (it always
 *    opens; bare K never does).
 * 2. "?" opens while typing a question mark.
 * 3. The palette lists runs that ended (it reads the live overview each open).
 * 4. A palette command stops or grants something (R14).
 * 5. The keyboard map lists a key that is not bound (it reads the registry).
 */
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { toast } from "sonner"; // P2e Task 8
import { activeRun, delivery, home as homeFixture, inboxItem, overview as overviewFixture, prLine, question, task, taskRow, tasks } from "../test/fixtures";
import { json, mockMatchMedia, renderApp } from "../test/utils";

afterEach(() => vi.unstubAllGlobals());
beforeAll(() => {
  // jsdom has neither; cmdk measures with ResizeObserver and scrolls the selected item
  globalThis.ResizeObserver ??= class { observe() {} unobserve() {} disconnect() {} };
  Element.prototype.scrollIntoView ??= () => {};
});
// the Chat page needs these two to show its composer
const chat = {
  "GET /api/conversation": () => json({ messages: [], orchestrator_on: true, next_before: null }),
  "GET /api/approvals": () => json({ cards: [], groups: [], notices: [] }),
};

const open = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.keyboard("{Control>}k{/Control}");
  return screen.findByRole("dialog", { name: "Command palette" });
};

describe("command palette", () => {
  it("Ctrl+K and Cmd+K open it from inside a focused textarea; the textarea gets no k", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderApp(<App />, { route: "/chat", routes: chat });
    const box = await screen.findByRole("textbox");
    await user.click(box);
    await user.keyboard("{Meta>}k{/Meta}");
    expect(await screen.findByRole("dialog", { name: "Command palette" })).toBeInTheDocument();
    expect(box).toHaveValue("");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Command palette" })).toBeNull());
    await user.click(box);
    await user.keyboard("k");
    expect(box).toHaveValue("k");
    expect(screen.queryByRole("dialog", { name: "Command palette" })).toBeNull();
  });

  it("lists the groups and items, and nothing that stops, pauses or grants", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderApp(<App />, {
      route: "/tasks",
      overview: { runs: [activeRun({ id: "r_9", short_title: "Tidy the docs" })] },
      inboxItems: [inboxItem({ key: "question:q_1", title: "Builder has a question" })],
    });
    await screen.findByRole("navigation", { name: "Main" });
    const dialog = await open(user);
    const names = ["Home", "Tasks", "Chat", "General", "Repositories", "Accounts", "Integrations", "Advanced"]; // P2e Task 5 + Task 9
    for (const name of names) expect(within(dialog).getAllByText(name).length).toBeGreaterThan(0);
    expect(await within(dialog).findByText("Tidy the docs")).toBeInTheDocument();
    expect(await within(dialog).findByText("Builder has a question")).toBeInTheDocument();
    expect(within(dialog).getByText("New task…")).toBeInTheDocument();
    expect(within(dialog).getByText("Keyboard shortcuts")).toBeInTheDocument();
    const headings = Array.from(dialog.querySelectorAll("[cmdk-group-heading]")).map((h) => h.textContent);
    expect(headings).toEqual(["Go to", "Agents", "Inbox", "Actions"]);
    for (const item of within(dialog).getAllByRole("option")) {
      expect(item.textContent).not.toMatch(/stop|pause|grant|allow|deny/i);
    }
  });

  it("choosing a run opens it; choosing New task… opens the sheet", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { router } = renderApp(<App />, {
      route: "/tasks",
      overview: { runs: [activeRun({ id: "r_9", short_title: "Tidy the docs" })] },
    });
    await screen.findByRole("navigation", { name: "Main" });
    let dialog = await open(user);
    await user.click(await within(dialog).findByText("Tidy the docs"));
    await waitFor(() => expect(router.location.pathname).toBe("/runs/r_9"));
    dialog = await open(user);
    await user.click(within(dialog).getByText("New task…"));
    expect(await screen.findByRole("dialog", { name: /new task/i })).toBeInTheDocument();
  });

  it("Agents also lists queued tasks (Up next) and opens the task page", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { router } = renderApp(<App />, {
      route: "/tasks",
      overview: { queue: [task({ id: "t_7", short_title: "Queued cleanup" })] },
    });
    await screen.findByRole("navigation", { name: "Main" });
    const dialog = await open(user);
    await user.click(await within(dialog).findByText("Queued cleanup"));
    await waitFor(() => expect(router.location.pathname).toBe("/tasks/t_7"));
  });

  it("an ended run is gone when the palette is reopened", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    let runs = [activeRun({ id: "r_9", short_title: "Tidy the docs" })];
    renderApp(<App />, { route: "/tasks", routes: { "GET /api/overview": () => json(overviewFixture({ runs })) } });
    await screen.findByRole("navigation", { name: "Main" });
    let dialog = await open(user);
    expect(await within(dialog).findByText("Tidy the docs")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Command palette" })).toBeNull());
    runs = [];
    dialog = await open(user);
    await waitFor(() => expect(within(dialog).queryByText("Tidy the docs")).toBeNull());
  });

  it("the phone's search button opens it", async () => {
    mockMatchMedia(false);
    const user = userEvent.setup();
    renderApp(<App />, { route: "/tasks" });
    await user.click(await screen.findByRole("button", { name: "Search" }));
    expect(await screen.findByRole("dialog", { name: "Command palette" })).toBeInTheDocument();
  });

  it("g then i goes to Issues (it was the old Inbox: Pair Task 25)", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { router } = renderApp(<App />, { route: "/tasks" });
    await screen.findByRole("navigation", { name: "Main" });
    await user.keyboard("gi");
    await waitFor(() => expect(router.location.pathname).toBe("/issues"));
  });
});

describe("keyboard map", () => {
  it('"?" in a textarea types a question mark and opens nothing', async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderApp(<App />, { route: "/chat", routes: chat });
    const box = await screen.findByRole("textbox");
    await user.click(box);
    await user.keyboard("?");
    expect(box).toHaveValue("?");
    expect(screen.queryByRole("dialog", { name: "Keyboard shortcuts" })).toBeNull();
  });

  it('"?" outside opens it; the item keys are listed only while Home is mounted', async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderApp(<App />, { route: "/tasks" });
    await screen.findByRole("navigation", { name: "Main" });
    await user.keyboard("?");
    let map = await screen.findByRole("dialog", { name: "Keyboard shortcuts" });
    expect(within(map).getByText("Command palette")).toBeInTheDocument();
    expect(within(map).queryByText("Clear item")).toBeNull();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Keyboard shortcuts" })).toBeNull());
    await user.click(screen.getByRole("link", { name: /Home/ }));
    await screen.findByRole("heading", { level: 1, name: "Home" });
    await user.keyboard("?");
    map = await screen.findByRole("dialog", { name: "Keyboard shortcuts" });
    // Pair Task 17: the board's keys (clear, snooze and undo sit in each card's ⋯)
    for (const label of ["Next card", "Previous card", "Run the card's action"]) {
      expect(within(map).getByText(label)).toBeInTheDocument();
    }
    expect(within(map).queryByText(/Move up in the queue/)).toBeNull();
  });
});


// P2e Task 8 (U13): the palette finds work and does a few things.
// Ways it can fail, written first:
// 1. a task, PR or run you can see on Home or Tasks cannot be found by its title or number;
// 2. the same task shows twice (it is in Home and in the Tasks list);
// 3. a hostile title is rendered as markup;
// 4. "Approve plan of…" lists a task that is not at the plan gate, or answers by a new path;
// 5. "Stop watching #n" stops a watch with no Undo, or lists a watch that is already stopped;
// 6. a verb fails and the person is told nothing (or told it worked);
// 7. a key hint is read out as part of the item's name.
describe("palette finds work and does things (P2e Task 8)", () => {
  const gateDetail = () => ({
    ...tasks.gate,
    runs: [],
    events: [],
    delivery: delivery({
      question_id: "q_g",
      latest_plan_id: "po_1",
      questions: [question({ id: "q_g", run_id: null, kind: "approval", status: "pending", body: { gate: "plan" } })],
    }),
  });
  const world = (extra: Record<string, never> = {}) => ({
    route: "/tasks",
    home: homeFixture({ moving: [tasks.building], ready: [{ task: tasks.delivered, pr: prLine() }] }),
    taskRows: [
      taskRow({ task: tasks.gate, section: "needs_you" }),
      taskRow({ task: tasks.building, section: "moving" }),
      taskRow({ task: tasks.delivered, section: "moving", pr: prLine() }),
      taskRow({ task: tasks.merged, section: "done", pr: prLine({ id: "w_7", number: 7, state: "stopped" }) }),
    ],
    ...extra,
  });
  const start = async (opts = world()) => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const rendered = renderApp(<App />, opts);
    await screen.findByRole("navigation", { name: "Main" });
    const dialog = await open(user);
    return { user, dialog, ...rendered };
  };

  it("finds a task by its title and opens it; a task in both queries shows once", async () => {
    const { user, dialog, router } = await start();
    await user.type(within(dialog).getByRole("combobox"), "Search filters");
    expect(await within(dialog).findAllByText("Search filters")).toHaveLength(1);
    await user.click(within(dialog).getByText("Search filters"));
    await waitFor(() => expect(router.location.pathname).toBe("/tasks/t_build"));
  });

  it("finds a pull request by its number and opens its task", async () => {
    const { user, dialog, router } = await start();
    await user.type(within(dialog).getByRole("combobox"), "412");
    await user.click(await within(dialog).findByRole("option", { name: /PR #412/ }));
    await waitFor(() => expect(router.location.pathname).toBe("/tasks/t_pr"));
  });

  it("task titles are plain text, never markup", async () => {
    const hostile = task({ id: "t_x", title: "<img src=x onerror=alert(1)>", short_title: "<img src=x onerror=alert(1)>" });
    const { dialog } = await start({ ...world(), taskRows: [taskRow({ task: hostile })] });
    expect(await within(dialog).findByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(dialog.querySelector("img")).toBeNull();
  });

  it("New delivery opens the New task sheet", async () => {
    const { user, dialog } = await start();
    await user.click(within(dialog).getByRole("option", { name: /New delivery/ }));
    expect(await screen.findByRole("dialog", { name: /new task/i })).toBeInTheDocument();
  });

  it("key hints sit inside items and are not part of their names", async () => {
    const { dialog } = await start();
    const item = within(dialog).getByRole("option", { name: "Tasks" });
    const keys = Array.from(item.querySelectorAll("kbd"));
    expect(keys.map((k) => k.textContent)).toEqual(["G", "T"]);
    for (const k of keys) expect(k.closest("[aria-hidden='true']")).not.toBeNull();
  });

  it("Approve plan of… lists only tasks at the plan gate and answers through the plan-gate path", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { calls } = renderApp(<App />, {
      ...world(),
      routes: {
        "GET /api/tasks/t_gate": () => json(gateDetail()),
        "POST /api/questions/q_g/answer": () => json({}),
      },
    });
    await screen.findByRole("navigation", { name: "Main" });
    const dialog = await open(user);
    await user.click(within(dialog).getByRole("option", { name: /Approve plan of…/ }));
    const options = await within(dialog).findAllByRole("option");
    expect(options.map((o) => o.textContent)).toEqual(["Invoice export", "Back"]);
    const success = vi.spyOn(toast, "success").mockReturnValue("t");
    await user.click(options[0]!);
    // R10: choosing the task only asks; nothing is sent until Approve
    expect(await within(dialog).findByText("Approve plan of Invoice export?")).toBeInTheDocument();
    expect(calls.some((c) => c.method === "POST")).toBe(false);
    await user.click(within(dialog).getByRole("option", { name: "Approve" }));
    await waitFor(() => expect(calls.find((c) => c.method === "POST")?.body).toEqual({
      answer: { action: "approve", plan_output_id: "po_1" },
    }));
    expect(calls.find((c) => c.method === "POST")?.path).toBe("/api/questions/q_g/answer");
    await waitFor(() => expect(success).toHaveBeenCalled());
    expect(String(success.mock.calls[0]?.[0])).toMatch(/Invoice export/);
  });

  it("Enter, Enter never approves: the confirm step starts on Cancel", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { calls } = renderApp(<App />, {
      ...world(),
      routes: {
        "GET /api/tasks/t_gate": () => json(gateDetail()),
        "POST /api/questions/q_g/answer": () => json({}),
      },
    });
    await screen.findByRole("navigation", { name: "Main" });
    const dialog = await open(user);
    await user.click(within(dialog).getByRole("option", { name: /Approve plan of…/ }));
    await within(dialog).findByRole("option", { name: "Invoice export" });
    await user.click(within(dialog).getByRole("combobox")); // keys go to the search box, as when typing
    await user.keyboard("{Enter}"); // picks the task
    const cancel = await within(dialog).findByRole("option", { name: "Cancel" });
    expect(cancel).toHaveAttribute("aria-selected", "true");
    expect(within(dialog).getAllByRole("option").map((o) => o.textContent)).toEqual(["Cancel", "Approve"]);
    await user.keyboard("{Enter}"); // the second Enter: Cancel
    expect(await within(dialog).findByRole("option", { name: "Invoice export" })).toBeInTheDocument(); // back to the list
    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  it.each([
    ["/", "/api/board"], // Pair Task 17: Home is the board
    ["/tasks", "/api/task-list"],
  ])("stopping a watch from %s refetches %s, so the watch leaves the page", async (route, path) => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { calls } = renderApp(<App />, { ...world(), route, routes: { "POST /api/pr-watches/w_1/stop": () => json({}) } });
    await screen.findByRole("navigation", { name: "Main" });
    const dialog = await open(user);
    const reads = () => calls.filter((c) => c.path.split("?")[0] === path).length; // Pair Task 17: ?idle=
    await waitFor(() => expect(reads()).toBeGreaterThan(0));
    const before = reads();
    vi.spyOn(toast, "success").mockReturnValue("t");
    const option = await within(dialog).findByRole("option", { name: /Stop watching #412/ });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    fireEvent.click(option);
    await vi.advanceTimersByTimeAsync(5100); // the stop waits out its Undo window
    vi.useRealTimers();
    await waitFor(() => expect(reads()).toBeGreaterThan(before));
  });

  it("Approve plan of… is absent when no task waits at the gate", async () => {
    const { dialog } = await start({ ...world(), taskRows: [taskRow({ task: tasks.building })] });
    expect(within(dialog).queryByRole("option", { name: /Approve plan of/ })).toBeNull();
  });

  it("a failed approval is told in plain words and not reported as done", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    renderApp(<App />, {
      ...world(),
      routes: {
        "GET /api/tasks/t_gate": () => json(gateDetail()),
        "POST /api/questions/q_g/answer": () => json({ detail: "That plan was replaced." }, 409),
      },
    });
    await screen.findByRole("navigation", { name: "Main" });
    const dialog = await open(user);
    await user.click(within(dialog).getByRole("option", { name: /Approve plan of…/ }));
    const success = vi.spyOn(toast, "success").mockReturnValue("t");
    const failure = vi.spyOn(toast, "error").mockReturnValue("t");
    await user.click((await within(dialog).findAllByRole("option"))[0]!);
    await user.click(await within(dialog).findByRole("option", { name: "Approve" }));
    await waitFor(() => expect(failure).toHaveBeenCalledWith("That plan was replaced."));
    expect(success).not.toHaveBeenCalled();
  });

  it("Stop watching #n is listed for live watches only; Undo sends nothing, the timeout sends one stop", async () => {
    mockMatchMedia(true);
    const user = userEvent.setup();
    const { calls } = renderApp(<App />, {
      ...world(),
      routes: { "POST /api/pr-watches/w_1/stop": () => json({}) },
    });
    await screen.findByRole("navigation", { name: "Main" });
    let dialog = await open(user);
    expect(within(dialog).queryByRole("option", { name: /Stop watching #7\b/ })).toBeNull();
    const success = vi.spyOn(toast, "success").mockReturnValue("t");
    const stops = () => calls.filter((c) => c.path === "/api/pr-watches/w_1/stop").length;
    // Stop, then Undo: nothing is sent, not even after the window
    await user.click(within(dialog).getByRole("option", { name: /Stop watching #412/ }));
    expect(String(success.mock.calls[0]?.[0])).toMatch(/octo\/app#412/);
    const opts = success.mock.calls[0]?.[1] as unknown as { action: { label: string; onClick: () => void } };
    expect(opts.action.label).toBe("Undo");
    opts.action.onClick();
    expect(calls.some((c) => c.path.endsWith("/rewatch"))).toBe(false);
    // Stop again and let the 5 s pass: one stop
    dialog = await open(user);
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    fireEvent.click(within(dialog).getByRole("option", { name: /Stop watching #412/ }));
    await vi.advanceTimersByTimeAsync(5100);
    vi.useRealTimers();
    await waitFor(() => expect(stops()).toBe(1));
  });
});

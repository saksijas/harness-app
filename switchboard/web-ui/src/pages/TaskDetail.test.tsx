import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { toast } from "sonner";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, test, vi } from "vitest";
import { delivery, event, run, task } from "../test/fixtures";
import { json, latestSource, mockApi, mockMatchMedia, renderPage } from "../test/utils";
import { TaskDetail } from "./TaskDetail";

// P2e Task 4: Done, Cancel task and the event log live in the Details panel,
// a column on a desktop (these tests) and a sheet on a phone (TaskPage.test.tsx).
beforeEach(() => mockMatchMedia(true));

// Pair Task 16: opening the page POSTs its ack; these tests count the page's
// other POSTs (close, queue, start).
const isClosePost = (c: { method: string; path: string }) => c.method === "POST" && !c.path.endsWith("/ack");

/** Open a folded part of the page ("Event log", "Every step"). */
async function unfold(name: string) {
  await userEvent.click(await screen.findByRole("button", { name: new RegExp(`^${name}`) }));
}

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
  const links = await screen.findAllByRole("link");
  expect(links.some((a) => a.getAttribute("href") === "/runs/r_1")).toBe(true);
  await unfold("Event log"); // P2e Task 4: the raw log is folded in Details
  expect(screen.getByText("task.status → active")).toBeInTheDocument();
  // P2e Task 2: Done waits out a 5 s Undo toast, then closes.
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const toasted = vi.spyOn(toast, "success").mockReturnValue("t");
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(toasted.mock.calls[0]?.[0]).toMatch(/done/);
  expect(calls.some((c) => isClosePost(c))).toBe(false);
  await act(async () => {
    vi.advanceTimersByTime(5100);
  });
  vi.useRealTimers();
  await waitFor(() =>
    expect(calls.find((c) => isClosePost(c))?.body).toEqual({ status: "done" }),
  );
});

test("Undo on Done closes nothing", async () => {
  const calls = mockApi({ "GET /api/tasks/t_1": () => json(detail) });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("list", { name: "Runs" });
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const toasted = vi.spyOn(toast, "success").mockReturnValue("t");
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  const opts = toasted.mock.calls[0]?.[1] as unknown as { action: { onClick: () => void } };
  opts.action.onClick();
  await act(async () => {
    vi.advanceTimersByTime(6000);
  });
  vi.useRealTimers();
  expect(calls.some((c) => isClosePost(c))).toBe(false);
});

/** The text a person sees without opening a Details disclosure (P2e Task 4: or
 * the Details panel, where ids and raw kinds belong). */
function visibleText(root: HTMLElement): string {
  const copy = root.cloneNode(true) as HTMLElement;
  for (const x of copy.querySelectorAll("[data-testid=location], [data-testid=search], .details-panel")) x.remove(); // the test router's location probe
  for (const d of copy.querySelectorAll("details")) {
    for (const child of Array.from(d.children)) if (child.tagName !== "SUMMARY") child.remove();
  }
  return copy.textContent ?? "";
}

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
      json({
        events: [
          event({
            id: 3,
            subject_id: "r_2",
            data: { text: "Reviewing" },
            step: { kind: "narration", icon: "say", text: "Reviewing", group: null, resets_at: null },
          }),
        ],
        next_before: null,
      }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  const runs = await screen.findByRole("list", { name: "Runs" });
  const review = within(runs).getByRole("link", { name: "Reviewer" }).closest("li") as HTMLElement;
  expect(within(review).getByText("Working")).toBeInTheDocument();
  // P2e Task 4: who ran it (runtime, account, branch) is Details
  const workers = screen.getByRole("list", { name: "Who ran it" });
  const reviewer = within(workers).getByText(/^Reviewer:/);
  for (const part of ["claude", "claude-b", "sb/t_1-review"]) expect(reviewer).toHaveTextContent(part);
  expect(within(screen.getByRole("region", { name: "Details" })).queryByText("Phase")).toBeNull(); // P2e Task 10: no internal word
  await unfold("Event log");
  expect(screen.getByText("task.phase (phase build)")).toBeInTheDocument();
  expect(await screen.findByText("Reviewing")).toBeInTheDocument();
  // repolish Task 7 (C29): no raw id or event kind outside a Details disclosure.
  expect(visibleText(document.body)).not.toMatch(/\b(r|t|q|wf)_[0-9a-f]+/);
  expect(visibleText(document.body)).not.toMatch(/\btask\.(phase|status|created)/);
  // Nothing invented for what M4 adds.
  expect(screen.queryByText(/pull request|validation|review findings/i)).toBeNull();
});

test("Cancel task asks first; keeping it closes nothing", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "POST /api/tasks/t_1/close": () => json(task({ status: "cancelled" })),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("list", { name: "Runs" });
  await userEvent.click(screen.getByRole("button", { name: "Cancel task" }));
  let dialog = await screen.findByRole("alertdialog");
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(calls.some((c) => isClosePost(c))).toBe(false);
  await userEvent.click(screen.getByRole("button", { name: "Cancel task" }));
  dialog = await screen.findByRole("alertdialog");
  await userEvent.click(within(dialog).getByRole("button", { name: "Cancel task" }));
  await waitFor(() =>
    expect(calls.find((c) => isClosePost(c))?.body).toEqual({ status: "cancelled" }),
  );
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

const DRAFT_STAGE = {
  kind: "delivery" as const,
  current: "plan",
  states: { plan: "waiting", build: "waiting", check: "waiting", review: "waiting", pr: "waiting" } as const,
  round: 0,
  round_cap: 5,
  reason: "draft" as const,
};

// M4 Task 19. Failure modes: (a) a delivery's page lacks its timeline, or a
// manual task's page gains one; (b) a draft delivery offers Queue (always a
// 409: the workflow owns it) instead of Start delivery; (c) a refused start
// hides its reason and fix.
test("a delivery shows its timeline; a draft starts with Start delivery", async () => {
  let status = "draft";
  const calls = mockApi({
    "GET /api/tasks/t_1": () =>
      json({
        ...task({ status: "draft", mode: "deliver", stage: DRAFT_STAGE }), // P2e Task 4: a delivery's stage
        runs: [],
        events: [],
        delivery: delivery({ status }),
      }),
    "GET /api/workflows/wf_1/candidates": () => json([]),
    "POST /api/tasks/t_1/start-delivery": () => {
      status = "active";
      return json(
        {
          detail: {
            reason: "repo app has no validation commands",
            fix: "add a validation: block to repos.yaml",
            message: "repo app has no validation commands (fix: add a validation: block to repos.yaml)",
          },
        },
        422,
      );
    },
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  expect(await screen.findByRole("region", { name: /Delivery/ })).toBeInTheDocument();
  expect(screen.getByRole("region", { name: /^Plan/ })).toBeInTheDocument(); // P2e Task 4: the stage cards
  expect(screen.queryByRole("button", { name: "Queue" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name: "Start delivery" }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("repo app has no validation commands");
  expect(alert).toHaveTextContent("add a validation: block to repos.yaml");
  expect(calls.filter((c) => c.path === "/api/tasks/t_1/start-delivery")).toHaveLength(1);
});

test("a manual task has no delivery section", async () => {
  mockApi({ "GET /api/tasks/t_1": () => json({ ...detail, delivery: null }) });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("list", { name: "Runs" });
  expect(screen.queryByRole("region", { name: /Delivery/ })).toBeNull();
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

// M4 final product: a long delivery's timeline is capped by the server; the
// page says older events are not shown (and says nothing otherwise).
test.each([true, false])("a delivery timeline truncated=%s", async (truncated) => {
  const events = [{ at: "2026-10-01T12:00:00+00:00", kind: "task.status", status: "active" }];
  mockApi({
    "GET /api/tasks/t_1": () =>
      json({ ...task({ mode: "deliver" }), runs: [], events, delivery: delivery({ events_truncated: truncated }) }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await unfold("Event log"); // P2e Task 4
  await screen.findByText("task.status → active");
  const note = screen.queryByText("Showing the newest 1 events; older ones are not shown.");
  expect(note !== null).toBe(truncated);
});

// keep-plans. Failure modes: (a) the saved plan is rendered as HTML (it is
// agent-written); (b) the newest copy is not the one shown; (c) a task with
// no saved plan gains an empty section.
test("a saved plan is shown as text only, newest first", async () => {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "GET /api/tasks/t_1/plans": () =>
      json([
        { name: "plan-20261001T120000Z.md", bytes: 5 },
        { name: "plan-20261001T130000Z.md", bytes: 30 },
      ]),
    "GET /api/tasks/t_1/plans/plan-20261001T130000Z.md": () =>
      json({ name: "plan-20261001T130000Z.md", text: "# Plan <img src=x onerror=alert(1)>" }),
  });
  const { container } = renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  expect(await screen.findByText("Saved plan")).toBeInTheDocument();
  expect(await screen.findByText(/# Plan <img src=x/)).toBeInTheDocument();
  expect(container.querySelector("img")).toBeNull();
  expect(calls.some((c) => c.path.endsWith("plan-20261001T130000Z.md"))).toBe(true);
});

test("no saved plan, no section", async () => {
  mockApi({ "GET /api/tasks/t_1": () => json(detail), "GET /api/tasks/t_1/plans": () => json([]) });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("list", { name: "Runs" });
  expect(screen.queryByText("Saved plan")).toBeNull();
});

// repolish Task 7 (fix round 1)
test("a failed start shows its reason in plain words, with the log under Details", async () => {
  mockApi({
    "GET /api/tasks/t_1": () =>
      json({
        ...task({
          status: "failed",
          // P2e Task 3: what sb/web/task_stage.py serves for a failed manual task
          stage: { kind: "manual", current: null, states: { build: "failed" }, round: null, round_cap: null, reason: "error" },
        }),
        runs: [],
        events: [
          { at: "2026-10-01T12:00:00+00:00", kind: "task.created", title: "Fix the README" },
          { at: "2026-10-01T12:01:00+00:00", kind: "task.start_failed", error: "no account has room" },
        ],
      }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  expect(await screen.findByText("Couldn't start this task: no account has room")).toBeInTheDocument();
  expect(visibleText(document.body)).not.toMatch(/task\.start_failed/);
  expect(visibleText(document.body)).toMatch(/Failed/); // P2e Task 3: was "Stuck"
});

test("run rows tell retries apart by relative time, absolute time in the title", async () => {
  mockApi({
    "GET /api/tasks/t_1": () =>
      json({
        ...task({ status: "active" }),
        runs: [
          run({ id: "r_2", role: "build", created_at: "2020-01-02T10:00:00+00:00" }),
          run({ id: "r_1", role: "build", created_at: "2020-01-01T10:00:00+00:00" }),
        ],
        events: [],
      }),
    "GET /api/runs/r_2/activity": () => json({ events: [], next_before: null }),
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  const runs = await screen.findByRole("list", { name: "Runs" });
  const rows = within(runs).getAllByRole("listitem");
  const stamps = rows.map((r) => r.querySelector("span[title]")!);
  expect(stamps).toHaveLength(2);
  expect(stamps[0]!.textContent).not.toBe("");
  expect(stamps[0]!.getAttribute("title")).not.toBe(stamps[1]!.getAttribute("title"));
});
// end repolish Task 7

// P2e Task 2 fix round 1: Done happens unless Undo is tapped.
// Ways it can fail, written first: a double tap sends two closes; leaving the
// page loses the close; Done and Cancel race; a failure vanishes into an unmounted page.
async function openWithDoneApi(post: () => Response | Promise<Response> = () => json(task({ status: "done" }))) {
  const calls = mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "POST /api/tasks/t_1/close": post,
  });
  const view = renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("list", { name: "Runs" });
  return { calls, view };
}
const posts = (calls: { method: string; path: string; body: unknown }[]) => calls.filter((c) => isClosePost(c));

test("Done: neutral toast, a second tap sends nothing, Cancel and Queue are off while it waits", async () => {
  const { calls } = await openWithDoneApi();
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  const toasted = vi.spyOn(toast, "success").mockReturnValue("t");
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(toasted.mock.calls[0]?.[0]).toBe("Marking this task done in 5 s");
  expect(screen.getByRole("button", { name: "Done" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Cancel task" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  await act(async () => {
    vi.advanceTimersByTime(5100);
  });
  vi.useRealTimers();
  await waitFor(() => expect(posts(calls)).toHaveLength(1));
  expect(toasted).toHaveBeenCalledWith("Task marked done");
});

test("Done: Undo re-enables the buttons", async () => {
  await openWithDoneApi();
  const toasted = vi.spyOn(toast, "success").mockReturnValue("t");
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  (toasted.mock.calls[0]?.[1] as unknown as { action: { onClick: () => void } }).action.onClick();
  await waitFor(() => expect(screen.getByRole("button", { name: "Done" })).toBeEnabled());
});

test("Done: pagehide sends the close at once with keepalive, once", async () => {
  const { calls } = await openWithDoneApi();
  vi.spyOn(toast, "success").mockReturnValue("t");
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(posts(calls)).toHaveLength(0);
  act(() => {
    window.dispatchEvent(new Event("pagehide"));
  });
  await waitFor(() => expect(posts(calls)).toHaveLength(1));
  expect(posts(calls)[0]?.body).toEqual({ status: "done" });
  await new Promise((r) => setTimeout(r, 50));
  expect(posts(calls)).toHaveLength(1);
});

test("Done: leaving the screen sends the close at once", async () => {
  const { calls, view } = await openWithDoneApi();
  vi.spyOn(toast, "success").mockReturnValue("t");
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  view.unmount();
  await waitFor(() => expect(posts(calls)).toHaveLength(1));
});

test("Done: a failed close is an error toast and the buttons come back", async () => {
  await openWithDoneApi(() => json({ detail: "Task is already closed." }, 409));
  vi.spyOn(toast, "success").mockReturnValue("t");
  const failed = vi.spyOn(toast, "error").mockReturnValue("e");
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  await act(async () => {
    vi.advanceTimersByTime(5100);
  });
  vi.useRealTimers();
  await waitFor(() => expect(failed).toHaveBeenCalledWith("Task is already closed."));
  await waitFor(() => expect(screen.getByRole("button", { name: "Done" })).toBeEnabled());
});

// P2e Task 2 fix round 2
test("Done: a hidden tab sends it, refreshes the task and frees the buttons", async () => {
  const { calls } = await openWithDoneApi();
  vi.spyOn(toast, "success").mockReturnValue("t");
  const gets = () => calls.filter((c) => c.method === "GET" && c.path === "/api/tasks/t_1").length;
  const before = gets();
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  act(() => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await waitFor(() => expect(posts(calls)).toHaveLength(1));
  await waitFor(() => expect(gets()).toBeGreaterThan(before)); // invalidated and refetched
  await waitFor(() => expect(screen.getByRole("button", { name: "Done" })).toBeEnabled());
});

test("Done: a failed send from a hidden tab tells the person; at pagehide it cannot", async () => {
  await openWithDoneApi(() => json({ detail: "Task is already closed." }, 409));
  vi.spyOn(toast, "success").mockReturnValue("t");
  const failed = vi.spyOn(toast, "error").mockReturnValue("e");
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  act(() => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await waitFor(() => expect(failed).toHaveBeenCalledWith("Task is already closed."));
});

// P2e final fix: a failed refetch kept nothing; the task stays with a notice above it.
test("a failed refetch keeps the task on screen under an error notice with Retry", async () => {
  let fail = false;
  mockApi({ "GET /api/tasks/t_1": () => (fail ? json({ detail: "boom" }, 500) : json(detail)) });
  const { client } = renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  expect(await screen.findByRole("heading", { level: 1, name: "Fix the README" })).toBeInTheDocument();
  fail = true;
  await act(async () => {
    await client.refetchQueries();
  });
  const notice = (await screen.findByText(/boom/)).closest("[role=alert]") as HTMLElement;
  expect(within(notice).getByRole("button", { name: /Retry/ })).toBeInTheDocument();
  expect(screen.getByRole("heading", { level: 1, name: "Fix the README" })).toBeInTheDocument();
  expect(screen.getByRole("list", { name: "Runs" })).toBeInTheDocument();
});

// P2c Task 7: helpers under the parent; a child names its parent
test("a parent lists its helpers and a child says whose helper it is", async () => {
  mockApi({
    "GET /api/tasks/t_1": () =>
      json({
        ...detail,
        helpers: [
          {
            id: "h_aaaaaaaaaaaa", kind: "review", state: "done", reason: null, child_task_id: "t_9",
            child_title: "Helper review for Fix the README", seen_sha7: "abc1234", created_at: "2026-10-01T12:00:00+00:00",
          },
        ],
      }),
    "GET /api/tasks/t_9": () =>
      json({ ...task({ id: "t_9", title: "Helper review for Fix the README", parent_id: "t_1", status: "done" }), runs: [], events: [], helper_of: { parent_id: "t_1", parent_title: "Fix the README", kind: "review" } }),
  });
  const first = renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  const card = await screen.findByTestId("helpers");
  expect(within(card).getByRole("link", { name: "Open review helper" })).toHaveAttribute("href", "/tasks/t_9");
  first.unmount();
  renderPage(<TaskDetail />, { path: "/tasks/t_9", route: "/tasks/:taskId" });
  expect(await screen.findByTestId("helper-of")).toHaveTextContent("Review helper of Fix the README");
});

// Pair Task 16: the shared card heads every Deliver and manual task page, and
// opening the page acknowledges the task (its unread dot ends). Ways it can
// fail: the card missing on one kind of task, or below the page's content;
// no ack, or an ack whose card is never read again (the dot stays).
test("puts the shared card at the top of every task page", async () => {
  const cardOf = (title: string) => ({
    task_id: "t_1", title, state: "working", dot: "working", preview: "Reading the queue",
    preview_kind: "message", repo: "app", branch: "sb/t_1", age_seconds: 60,
    primary: { label: "Open", action: "open", href: "/tasks/t_1", question_id: null, item_key: null },
    menu: [], step: null, children: [], unread: false, settled_at: null,
  });
  for (const kind of ["deliver", "manual"] as const) {
    const title = kind === "deliver" ? "Deliver the export" : "Fix the README";
    mockApi({
      "GET /api/tasks/t_1": () =>
        json(kind === "deliver"
          ? { ...task({ mode: "deliver", title, stage: DRAFT_STAGE }), runs: [], events: [], delivery: delivery() }
          : { ...detail, delivery: null }),
      "GET /api/tasks/t_1/card": () => json(cardOf(title)),
      "GET /api/workflows/wf_1/candidates": () => json([]),
      "POST /api/tasks/t_1/ack": () => json({ acknowledged_at: "2026-10-19T10:00:00+00:00" }),
    });
    const { unmount } = renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
    const article = await screen.findByRole("article", { name: new RegExp(title) });
    expect(within(article).getByText("Reading the queue")).toBeInTheDocument();
    const activity = screen.getByRole("region", { name: "Activity" });
    expect(article.compareDocumentPosition(activity) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    unmount();
  }
});

test("opening the task page acknowledges it and its unread dot clears", async () => {
  let unread = true;
  const calls = mockApi({
    "GET /api/tasks/t_1": () => json(detail),
    "GET /api/tasks/t_1/card": () =>
      json({
        task_id: "t_1", title: "Fix the README", state: "working", dot: "working", preview: "",
        preview_kind: "none", repo: "app", branch: null, age_seconds: 0,
        primary: { label: "Open", action: "open", href: "/tasks/t_1", question_id: null, item_key: null },
        menu: [], step: null, children: [], unread, settled_at: null,
      }),
    "POST /api/tasks/t_1/ack": () => {
      unread = false;
      return json({ acknowledged_at: "2026-10-19T10:00:00+00:00" });
    },
  });
  renderPage(<TaskDetail />, { path: "/tasks/t_1", route: "/tasks/:taskId" });
  await screen.findByRole("article", { name: /Fix the README/ });
  await waitFor(() => expect(screen.queryByRole("img", { name: "Unread" })).toBeNull());
  expect(calls.filter((c) => c.method === "POST" && c.path === "/api/tasks/t_1/ack")).toHaveLength(1);
});

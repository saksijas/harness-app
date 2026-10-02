/*
 * Failure modes (written before the code):
 * 1. Live events are missing until a reload, a resent event appears twice,
 *    or every event refetches the whole activity page.
 * 2. "Load older" loses or repeats lines, or stays visible at the beginning;
 *    after the newest page is refetched (reconnect reset, window focus) the
 *    older lines sit next to it with a silent gap.
 * 3. Files: binary or untracked files shown as `+null`, truncation hidden,
 *    the backend's error swallowed.
 * 4. Send clears the box on failure, interrupt mode is lost, Stop without
 *    confirmation, a closed run (409) offers controls that can only fail and
 *    the error is not shown where the user acted.
 * 5. The run's pending question is only answerable on another page — or it is
 *    pre-selected, so `a`/`d` answer a question the user never looked at, a
 *    replacement question inherits the selection, or typing a message to the
 *    agent fires the shortcut.
 * 6. Agent text rendered as HTML; the worker (runtime, account, branch) not
 *    shown.
 * Fix round 1:
 * 7. A long chatty run grows the feed without bound, and every keystroke or
 *    live refetch re-merges and re-renders the whole feed (typing lags).
 * 8. A refetched newest page that overlaps the loaded lines throws them away;
 *    a stale "Older activity" error outlives the pages it was about.
 * 9. "Sent." lingers while the user writes the next message; a 409 notice
 *    vanishes with the question card.
 * M3b (Task 10):
 * 10. The run's persona and effective setup are invisible on the run page; a
 *     run from before M3b (setup: null) breaks it.
 */
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { event, personaSnapshot, question, run, setupOut, task } from "../test/fixtures";
import { type Call, json, latestSource, mockApi, renderPage } from "../test/utils";
import { RunDetail } from "./RunDetail";

// Counts how often the feed renders its lines (the real describeEvent runs).
const format = vi.hoisted(() => ({ calls: 0 }));
vi.mock("../lib/format", async (importOriginal) => {
  const real = await importOriginal<typeof import("../lib/format")>();
  return {
    ...real,
    describeEvent: (...args: Parameters<typeof real.describeEvent>) => {
      format.calls += 1;
      return real.describeEvent(...args);
    },
  };
});

function api(overrides = {}) {
  return mockApi({
    "GET /api/runs/r_1": () => json({ ...run(), events: [] }),
    "GET /api/tasks/t_1": () => json({ ...task({ status: "active" }), runs: [run()], events: [] }),
    "GET /api/runs/r_1/activity": (_body, url) =>
      url.searchParams.get("before")
        ? json({ events: [event({ id: 1, data: { text: "very first" } })], next_before: null })
        : json({ events: [event({ id: 2 })], next_before: 2 }),
    "GET /api/runs/r_1/files": () =>
      json({
        base: "abc",
        total: 2,
        error: null,
        files: [
          { path: "README.md", added: 3, deleted: 1, untracked: false },
          { path: "notes.md", added: null, deleted: null, untracked: true },
        ],
      }),
    "GET /api/inbox": () => json({ questions: [], runs: [] }),
    ...overrides,
  });
}

function open() {
  return renderPage(<RunDetail />, { path: "/runs/r_1", route: "/runs/:runId" });
}

const answers = (calls: Call[]) =>
  calls.filter((c) => c.path.startsWith("/api/questions/"));

test("shows the activity, then appends live events once without refetching", async () => {
  const calls = api();
  open();
  expect(await screen.findByText("Reading the code")).toBeInTheDocument();
  expect(await screen.findByRole("link", { name: "Fix the README" })).toBeInTheDocument();
  const tool = event({ id: 3, kind: "run.tool", data: { tool: "Bash", summary: "uv run pytest" } });
  act(() => {
    latestSource().emit(tool);
    latestSource().emit(tool); // a reconnect may resend it
  });
  expect(await screen.findAllByText("Bash: uv run pytest")).toHaveLength(1);
  const activityFetches = calls.filter((c) => c.path.startsWith("/api/runs/r_1/activity"));
  expect(activityFetches).toHaveLength(1);
});

test("agent text is text, and the worker is identified", async () => {
  api({
    "GET /api/runs/r_1/activity": () =>
      json({
        events: [event({ id: 2, data: { text: "<img src=x onerror=alert(1)>done" } })],
        next_before: null,
      }),
  });
  open();
  const feed = await screen.findByRole("list", { name: "Activity" });
  expect(await within(feed).findByText("<img src=x onerror=alert(1)>done")).toBeInTheDocument();
  expect(feed.querySelector("img")).toBeNull();
  const worker = screen.getByLabelText("Worker");
  expect(worker).toHaveTextContent("claude");
  expect(worker).toHaveTextContent("claude-a");
  expect(worker).toHaveTextContent("sb/t_1");
});

test("older activity loads on demand", async () => {
  api();
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Load older" }));
  expect(await screen.findByText("very first")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
});

test("a refetched newest page drops older lines that would leave a gap", async () => {
  let head = { events: [event({ id: 2 })], next_before: 2 };
  const calls = api({
    "GET /api/runs/r_1/activity": (_body: unknown, url: URL) => {
      const before = url.searchParams.get("before");
      if (before === "2") {
        return json({ events: [event({ id: 1, data: { text: "very first" } })], next_before: null });
      }
      if (before === "6") {
        return json({ events: [event({ id: 5, data: { text: "in the gap" } })], next_before: 2 });
      }
      return json(head);
    },
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Load older" }));
  expect(await screen.findByText("very first")).toBeInTheDocument();

  // The stream reconnected without a cursor: everything refetches, and the
  // newest page now starts after events the page never saw.
  head = { events: [event({ id: 6, data: { text: "newest" } })], next_before: 6 };
  act(() => latestSource().dispatch("reset"));
  expect(await screen.findByText("newest")).toBeInTheDocument();
  expect(screen.queryByText("very first")).toBeNull();

  await userEvent.click(screen.getByRole("button", { name: "Load older" }));
  expect(await screen.findByText("in the gap")).toBeInTheDocument();
  expect(calls.some((c) => c.path.includes("before=6"))).toBe(true);
});

test("files changed are listed", async () => {
  api();
  open();
  const files = await screen.findByRole("list", { name: "Files changed" });
  await waitFor(() => expect(files).toHaveTextContent("README.md +3 −1"));
  expect(files).toHaveTextContent("notes.md new");
});

test("files: binary, truncation, totals and the backend's error", async () => {
  api({
    "GET /api/runs/r_1/files": () =>
      json({
        base: "abc",
        total: 5,
        error: null,
        files: [
          { path: "a.py", added: 2, deleted: 1, untracked: false },
          { path: "logo.png", added: null, deleted: null, untracked: false },
          { path: "b.py", added: 4, deleted: 0, untracked: false },
        ],
      }),
  });
  open();
  const files = await screen.findByRole("list", { name: "Files changed" });
  await waitFor(() => expect(files).toHaveTextContent("logo.png binary"));
  expect(files).not.toHaveTextContent("null");
  expect(screen.getByText("and 2 more")).toBeInTheDocument();
  expect(screen.getByText(/5 files · \+6 −1 in the 3 shown/)).toBeInTheDocument();
});

test("files: the backend's error is shown", async () => {
  api({
    "GET /api/runs/r_1/files": () =>
      json({ base: null, total: 0, error: "no branch yet", files: [] }),
  });
  open();
  expect(await screen.findByText("Files unavailable: no branch yet")).toBeInTheDocument();
});

test("send, interrupt-and-send and stop (with confirmation)", async () => {
  const calls = api({
    "POST /api/runs/r_1/send": () => json({ status: "sent" }),
    "POST /api/runs/r_1/stop": () => json(run({ status: "stopped" })),
  });
  open();
  const box = await screen.findByLabelText("Message to the agent");
  expect(box).toHaveAttribute("maxLength", "32000"); // the API's cap
  await userEvent.type(box, "Also update the docs");
  await userEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(box).toHaveValue(""));
  expect(calls.find((c) => c.path === "/api/runs/r_1/send")?.body).toEqual({
    text: "Also update the docs",
    mode: "queue",
  });
  await userEvent.type(box, "Stop that");
  await userEvent.click(screen.getByRole("button", { name: "Interrupt and send" }));
  await waitFor(() =>
    expect(calls.filter((c) => c.path === "/api/runs/r_1/send").at(-1)?.body).toEqual({
      text: "Stop that",
      mode: "interrupt",
    }),
  );
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false);
  await userEvent.click(screen.getByRole("button", { name: "Stop" }));
  expect(calls.some((c) => c.path === "/api/runs/r_1/stop")).toBe(false);
  confirm.mockReturnValueOnce(true);
  await userEvent.click(screen.getByRole("button", { name: "Stop" }));
  await waitFor(() => expect(calls.some((c) => c.path === "/api/runs/r_1/stop")).toBe(true));
  confirm.mockRestore();
});

test("a failed send keeps the text and shows why", async () => {
  api({ "POST /api/runs/r_1/send": () => json({ detail: "run is closed" }, 409) });
  open();
  const box = await screen.findByLabelText("Message to the agent");
  await userEvent.type(box, "Keep me");
  await userEvent.click(screen.getByRole("button", { name: "Send" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Not sent: run is closed");
  expect(box).toHaveValue("Keep me");
});

test("interrupt posts once and a 409 is shown inline", async () => {
  const calls = api({
    "POST /api/runs/r_1/interrupt": () => json({ detail: "run is not running" }, 409),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Interrupt" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Interrupt failed: run is not running",
  );
  expect(calls.filter((c) => c.path === "/api/runs/r_1/interrupt")).toHaveLength(1);
});

test("a closed run explains why it cannot be steered", async () => {
  api({ "GET /api/runs/r_1": () => json({ ...run({ status: "stopped" }), events: [] }) });
  open();
  expect(await screen.findByText(/This run is stopped/)).toBeInTheDocument();
  expect(screen.getByLabelText("Message to the agent")).toBeDisabled();
  expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Interrupt" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Stop" })).toBeDisabled();
});

test("a pending question for this run is answerable here", async () => {
  api({
    "GET /api/inbox": () => json({ questions: [question({ run_id: "r_1" })], runs: [] }),
  });
  open();
  expect(await screen.findByRole("button", { name: /Allow/ })).toBeInTheDocument();
});

test("a/d answer the question only after the user selects it, never while typing", async () => {
  const calls = api({
    "GET /api/inbox": () => json({ questions: [question({ run_id: "r_1" })], runs: [] }),
    "POST /api/questions/q_1/answer": () => json(question({ status: "answered" })),
  });
  open();
  const card = await screen.findByRole("article", { name: "Permission question" });
  await userEvent.keyboard("a");
  expect(answers(calls)).toHaveLength(0);

  await userEvent.click(within(card).getByText("Claude wants to push"));
  const box = screen.getByLabelText("Message to the agent");
  await userEvent.type(box, "a");
  expect(box).toHaveValue("a");
  expect(answers(calls)).toHaveLength(0);

  box.blur();
  await userEvent.keyboard("a");
  await waitFor(() => expect(answers(calls)).toHaveLength(1));
  expect(answers(calls)[0]?.body).toEqual({ answer: { allow: true, message: "" } });
});

test("a question replacing the selected one is not selected", async () => {
  let pending = question({ id: "q_1", run_id: "r_1" });
  const calls = api({
    "GET /api/inbox": () => json({ questions: [pending], runs: [] }),
  });
  open();
  const card = await screen.findByRole("article", { name: "Permission question" });
  await userEvent.click(within(card).getByText("Claude wants to push"));

  pending = question({ id: "q_2", run_id: "r_1", body: { tool: "Write", title: "Write x.py" } });
  act(() =>
    latestSource().emit(
      event({ id: 9, subject_type: "question", subject_id: "q_1", kind: "question.answered", data: {} }),
    ),
  );
  expect(await screen.findByText("Write x.py")).toBeInTheDocument();
  await userEvent.keyboard("a");
  expect(answers(calls)).toHaveLength(0);
});

const line = (id: number) => event({ id, data: { text: `line ${id}` } });

test("the newest page keeps the latest 500 live events; Load older reaches the rest", async () => {
  api({
    "GET /api/runs/r_1/activity": (_body: unknown, url: URL) => {
      const before = Number(url.searchParams.get("before") ?? 0);
      if (!before) return json({ events: [line(2)], next_before: 2 });
      const from = Math.max(1, before - 100);
      const ids = Array.from({ length: before - from }, (_, i) => from + i);
      return json({ events: ids.map(line), next_before: from > 1 ? from : null });
    },
  });
  open();
  expect(await screen.findByText("line 2")).toBeInTheDocument();
  act(() => {
    for (let id = 3; id <= 602; id++) latestSource().emit(line(id));
  });
  expect(await screen.findByText("line 602")).toBeInTheDocument();
  const feed = screen.getByRole("list", { name: "Activity" });
  expect(within(feed).getAllByRole("listitem")).toHaveLength(500);
  expect(screen.queryByText("line 102")).toBeNull();

  await userEvent.click(screen.getByRole("button", { name: "Load older" }));
  expect(await screen.findByText("line 102")).toBeInTheDocument();
  expect(screen.getByText("line 3")).toBeInTheDocument();
  expect(within(feed).getAllByRole("listitem")).toHaveLength(600);
});

test("typing a message does not re-render the feed", async () => {
  api();
  open();
  const box = await screen.findByLabelText("Message to the agent");
  await screen.findByText("Reading the code");
  const before = format.calls;
  await userEvent.type(box, "hello there");
  expect(box).toHaveValue("hello there");
  expect(format.calls).toBe(before);
});

test("a refetched newest page that overlaps keeps the older lines", async () => {
  let head = { events: [event({ id: 2, data: { text: "second" } })], next_before: 2 };
  api({
    "GET /api/runs/r_1/activity": (_body: unknown, url: URL) =>
      url.searchParams.get("before")
        ? json({ events: [event({ id: 1, data: { text: "very first" } })], next_before: null })
        : json(head),
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Load older" }));
  expect(await screen.findByText("very first")).toBeInTheDocument();
  act(() => latestSource().emit(event({ id: 3, data: { text: "third" } })));
  expect(await screen.findByText("third")).toBeInTheDocument();

  // e.g. a window-focus refetch: the newest page now starts at "third".
  head = {
    events: [event({ id: 3, data: { text: "third" } }), event({ id: 4, data: { text: "fourth" } })],
    next_before: 3,
  };
  act(() => latestSource().dispatch("reset"));
  expect(await screen.findByText("fourth")).toBeInTheDocument();
  for (const text of ["very first", "second", "third"]) {
    expect(screen.getByText(text)).toBeInTheDocument();
  }
  expect(screen.getAllByText("third")).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
});

test("a stale older-activity error goes when the older lines are dropped", async () => {
  let head = { events: [event({ id: 2 })], next_before: 2 };
  api({
    "GET /api/runs/r_1/activity": (_body: unknown, url: URL) => {
      const before = url.searchParams.get("before");
      if (before === "2") {
        return json({ events: [event({ id: 1, data: { text: "very first" } })], next_before: 1 });
      }
      if (before === "1") return json({ detail: "database is busy" }, 500);
      return json(head);
    },
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: "Load older" }));
  await screen.findByText("very first");
  await userEvent.click(screen.getByRole("button", { name: "Load older" }));
  expect(await screen.findByText("Older activity: database is busy")).toBeInTheDocument();

  head = { events: [event({ id: 6, data: { text: "newest" } })], next_before: 6 };
  act(() => latestSource().dispatch("reset"));
  expect(await screen.findByText("newest")).toBeInTheDocument();
  await waitFor(() => expect(screen.queryByText(/Older activity/)).toBeNull());
});

test("the send confirmation clears when the user writes again", async () => {
  api({ "POST /api/runs/r_1/send": () => json({ status: "queued" }) });
  open();
  const box = await screen.findByLabelText("Message to the agent");
  await userEvent.type(box, "first");
  await userEvent.click(screen.getByRole("button", { name: "Send" }));
  expect(await screen.findByText("Queued for the agent.")).toBeInTheDocument();
  await userEvent.type(box, "n");
  expect(screen.queryByText("Queued for the agent.")).toBeNull();
});

test("a 409 notice outlives the question card", async () => {
  let questions = [question({ run_id: "r_1" })];
  const calls = api({
    "GET /api/inbox": () => json({ questions, runs: [] }),
    "POST /api/questions/q_1/answer": () => {
      questions = [];
      return json(
        { detail: { answered_by: "mustafa", answered_via: "telegram", status: "answered" } },
        409,
      );
    },
  });
  open();
  await userEvent.click(await screen.findByRole("button", { name: /Allow/ }));
  await waitFor(() => expect(screen.queryByRole("article")).toBeNull());
  expect(calls.filter((c) => c.path === "/api/inbox").length).toBeGreaterThan(1);
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Claude wants to push: Already answered by mustafa via telegram.",
  );
});

test("shows the run's setup between steering and files", async () => {
  api({
    "GET /api/runs/r_1": () =>
      json({
        ...run(),
        events: [],
        persona: personaSnapshot(),
        setup: setupOut({ instructions: "Persona text." }),
      }),
  });
  open();
  const heading = await screen.findByRole("heading", { name: "Setup" });
  expect(screen.getByText("Persona text.", { selector: "pre" })).toBeInTheDocument();
  const files = screen.getByRole("heading", { name: "Files changed" });
  expect(heading.compareDocumentPosition(files) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("a run from before setup was recorded says so", async () => {
  api({
    "GET /api/runs/r_1": () =>
      json({
        ...run(),
        events: [],
        persona: personaSnapshot({ name: "(no persona)" }),
        setup: null,
      }),
  });
  open();
  expect(await screen.findByText(/before setup was recorded/)).toBeInTheDocument();
});

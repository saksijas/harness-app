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
 * repolish Task 11 (Task → Plan → Work → Result):
 * 11. No non-hidden step yet reads "Builder is undefined".
 * 12. A plan with zero done reads "Step 0 of 3" (k = first active + 1, else
 *     done + 1, capped at n).
 * 13. "mostly" claimed when no folder holds more than half.
 * 14. The composer's interrupt path is reachable by a single tap on Send.
 * 15. Details collapsed hides the run id from tests (they read `data-run-id`).
 */
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import type { ApiEvent, RunDetail as RunDetailData } from "../api/types";
import { FilesSummary } from "../components/FilesSummary";
import { PlanChecklist } from "../components/PlanChecklist";
import { event as baseEvent, personaSnapshot, question, run, setupOut, task } from "../test/fixtures";
import { type Call, json, latestSource, mockApi, renderPage } from "../test/utils";
import { RunDetail, statusSentence } from "./RunDetail";

// repolish Task 11: the page shows the server's steps; fixture events get the
// step the server would serve (narration for text, a tool line for tools).
function event(overrides: Partial<ApiEvent> = {}): ApiEvent {
  const e = baseEvent(overrides);
  if (e.step !== undefined || e.subject_type !== "run") return e;
  const d = e.data as Record<string, string>;
  if (e.kind === "run.message") {
    return { ...e, step: { kind: "narration", icon: "say", text: d.text ?? "", group: null } };
  }
  if (e.kind === "run.tool") {
    return { ...e, step: { kind: "tool", icon: "run", text: `${d.tool}: ${d.summary}`, group: "run" } };
  }
  return e;
}

// Counts how often the timeline groups its lines (the real groupSteps runs).
const steps = vi.hoisted(() => ({ calls: 0 }));
vi.mock("../lib/steps", async (importOriginal) => {
  const real = await importOriginal<typeof import("../lib/steps")>();
  return {
    ...real,
    groupSteps: (...args: Parameters<typeof real.groupSteps>) => {
      steps.calls += 1;
      return real.groupSteps(...args);
    },
  };
});
// end repolish Task 11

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
  expect(screen.getByText("2 files changed — mostly top level (2)")).toBeInTheDocument(); // repolish Task 11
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
  // repolish Task 11: one line, then a folder with its totals (binary counts 0).
  expect(screen.getByText("5 files changed — mostly top level (3)")).toBeInTheDocument();
  expect(screen.getByText("+6 −1")).toBeInTheDocument();
});

test("files: the backend's error is shown", async () => {
  api({
    "GET /api/runs/r_1/files": () =>
      json({ base: null, total: 0, error: "no branch yet", files: [] }),
  });
  open();
  expect(await screen.findByText("Files unavailable: no branch yet")).toBeInTheDocument();
});

test("send, send-now (interrupts) and stop (with confirmation)", async () => {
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
  // repolish Task 11: interrupting needs its own tap in the ⋯ menu.
  await userEvent.click(screen.getByText("More send options"));
  await userEvent.click(screen.getByRole("button", { name: "Send now (interrupts current step)" }));
  await waitFor(() =>
    expect(calls.filter((c) => c.path === "/api/runs/r_1/send").at(-1)?.body).toEqual({
      text: "Stop that",
      mode: "interrupt",
    }),
  );
  await userEvent.click(screen.getByRole("button", { name: "Stop" }));
  let dialog = await screen.findByRole("alertdialog");
  expect(dialog).toHaveTextContent(/session ends/);
  await userEvent.click(within(dialog).getByRole("button", { name: "Keep it" }));
  expect(calls.some((c) => c.path === "/api/runs/r_1/stop")).toBe(false);
  await userEvent.click(screen.getByRole("button", { name: "Stop" }));
  dialog = await screen.findByRole("alertdialog");
  await userEvent.click(within(dialog).getByRole("button", { name: "Stop run" }));
  await waitFor(() => expect(calls.some((c) => c.path === "/api/runs/r_1/stop")).toBe(true));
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
  await userEvent.click(await screen.findByRole("button", { name: "Pause" })); // repolish Task 11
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
  expect(screen.getByRole("button", { name: "Pause" })).toBeDisabled(); // repolish Task 11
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
  // `hidden: true` skips the per-element visibility check (getComputedStyle
  // up every ancestor), which costs ~0.5 ms a line in jsdom: 500 lines took
  // ~300 ms alone and passed the 5 s timeout under a loaded suite.
  const items = () => within(feed).getAllByRole("listitem", { hidden: true });
  expect(items()).toHaveLength(500);
  expect(screen.queryByText("line 102")).toBeNull();

  await userEvent.click(screen.getByRole("button", { name: "Load older" }));
  expect(await screen.findByText("line 102")).toBeInTheDocument();
  expect(screen.getByText("line 3")).toBeInTheDocument();
  expect(items()).toHaveLength(600);
});

test("typing a message does not re-render the feed", async () => {
  api();
  open();
  const box = await screen.findByLabelText("Message to the agent");
  await screen.findByText("Reading the code");
  const before = steps.calls;
  await userEvent.type(box, "hello there");
  expect(box).toHaveValue("hello there");
  expect(steps.calls).toBe(before);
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
  // repolish Task 11: the run page is an article too; look for the card.
  await waitFor(() => expect(screen.queryByRole("article", { name: "Permission question" })).toBeNull());
  expect(calls.filter((c) => c.path === "/api/inbox").length).toBeGreaterThan(1);
  expect(screen.getByRole("alert")).toHaveTextContent(
    "Claude wants to push: Already answered by mustafa via telegram.",
  );
});

test("shows the run's setup under Details, before the result", async () => {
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
  // repolish Task 11: setup lives in the Details disclosure.
  expect(heading.closest("details")).toHaveClass("run-details");
  const files = screen.getByRole("heading", { name: "Result" });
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

// repolish Task 11: Task → Plan → Work → Result.
const minutesAgo = (n: number) => new Date(Date.now() - n * 60_000).toISOString();

function stepEvent(kind: string, group: string | null, text: string, id = 10): ApiEvent {
  return baseEvent({ id, kind: "run.tool", data: { summary: text }, step: { kind, icon: "run", text, group } });
}

function renderRun(
  o: Partial<RunDetailData> & { events?: ApiEvent[] } = {},
  overrides: Parameters<typeof api>[0] = {},
) {
  const { events = [], ...detail } = o;
  const calls = api({
    "GET /api/runs/r_1": () => json({ ...run(), ...detail, events: [] }),
    "GET /api/runs/r_1/activity": () => json({ events, next_before: null }),
    ...overrides,
  });
  open();
  return calls;
}

function detail(o: Partial<RunDetailData> & { pending_question_id?: string | null } = {}) {
  return { ...run(), events: [], persona: personaSnapshot(), ...o } as RunDetailData & {
    pending_question_id?: string | null;
  };
}

test("leads with a status sentence (repolish Task 11)", async () => {
  renderRun({
    status: "running",
    role: "build",
    created_at: minutesAgo(14),
    events: [stepEvent("tool", "run", "Ran the tests")],
  });
  expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent(
    "Builder — Ran the tests. Started 14 min ago.",
  );
  expect(document.querySelector("article.run")).toHaveAttribute("data-run-id", "r_1");
});

test("the status sentence, state by state", () => {
  const now = Date.parse("2026-10-08T12:00:00Z");
  const at = (n: number) => new Date(now - n * 60_000).toISOString();
  const s = (o: Parameters<typeof detail>[0], latest: string | null = null) =>
    statusSentence(detail({ created_at: at(14), last_activity_at: at(5), ...o }), latest, now);
  expect(s({ status: "running" }, "Ran the tests")).toBe("Builder — Ran the tests. Started 14 min ago.");
  expect(s({ status: "running" }, "Audit first.")).toBe("Builder — Audit first. Started 14 min ago.");
  expect(s({ status: "running" })).toBe("Builder is starting. Started 14 min ago.");
  expect(s({ status: "starting", role: "plan" })).toBe("Planner is starting. Started 14 min ago.");
  expect(s({ status: "running", pending_question_id: "q_1" })).toBe("Builder needs you.");
  expect(s({ status: "waiting" })).toBe("Builder needs you.");
  const quiet = { minutes_since_output: 12 } as NonNullable<RunDetailData["heartbeat"]>;
  expect(s({ status: "running", heartbeat: quiet })).toBe("Builder has been quiet for 12 min.");
  expect(s({ status: "idle", role: "review" })).toBe("Reviewer finished its turn 5 min ago.");
  expect(s({ status: "failed" })).toBe("Builder stopped after an error.");
  expect(s({ status: "done" })).toBe("Builder finished 5 min ago.");
  expect(s({ status: "stopped" })).toBe("Builder finished 5 min ago.");
});

test("a hidden step is not the latest step", async () => {
  renderRun({
    created_at: minutesAgo(3),
    events: [stepEvent("tool", "read", "Read a.py", 10), stepEvent("hidden", null, "noise", 11)],
  });
  expect(await screen.findByRole("heading", { level: 1 })).toHaveTextContent(
    "Builder — Read a.py. Started 3 min ago.",
  );
});

test("the plan checklist: done, in progress, to do", () => {
  render(
    <PlanChecklist
      items={[
        { text: "Read the code", state: "done" },
        { text: "Write the fix", state: "active" },
        { text: "Run the tests", state: "pending" },
      ]}
    />,
  );
  const plan = screen.getByRole("list", { name: "Plan" });
  const items = within(plan).getAllByRole("listitem");
  expect(items.map((li) => li.textContent)).toEqual(["✓Read the code", "●Write the fix", "○Run the tests"]);
  expect(within(items[0]!).getByRole("img", { name: "done" })).toBeInTheDocument();
  expect(within(items[1]!).getByRole("img", { name: "in progress" })).toBeInTheDocument();
  expect(within(items[2]!).getByRole("img", { name: "to do" })).toBeInTheDocument();
  expect(screen.getByText("Step 2 of 3")).toBeInTheDocument();
});

test("the plan step count with nothing active", () => {
  const items = (states: ("done" | "pending")[]) => states.map((state, i) => ({ text: `s${i}`, state }));
  const { rerender } = render(<PlanChecklist items={items(["pending", "pending", "pending"])} />);
  expect(screen.getByText("Step 1 of 3")).toBeInTheDocument();
  rerender(<PlanChecklist items={items(["done", "pending", "pending"])} />);
  expect(screen.getByText("Step 2 of 3")).toBeInTheDocument();
  rerender(<PlanChecklist items={items(["done", "done", "done"])} />);
  expect(screen.getByText("Step 3 of 3")).toBeInTheDocument();
});

test("the run page shows its plan, or how long it has run", async () => {
  renderRun({ created_at: minutesAgo(14), plan: [{ text: "Only step", state: "active" }] });
  expect(await screen.findByRole("list", { name: "Plan" })).toHaveTextContent("Only step");
  expect(screen.getByText("Step 1 of 1")).toBeInTheDocument();
  cleanup();
  renderRun({ created_at: minutesAgo(14), plan: null });
  expect(await screen.findByText("Running for 14 min")).toBeInTheDocument();
  expect(screen.queryByRole("list", { name: "Plan" })).toBeNull();
});

function changed(paths: string[], total = paths.length) {
  return {
    base: "abc",
    total,
    error: null,
    files: paths.map((path) => ({ path, added: 1, deleted: 0, untracked: false })),
  };
}

test("files summary: mostly one folder", () => {
  const paths = [
    ...Array.from({ length: 196 }, (_, i) => `docs/page-${i}.md`),
    ...Array.from({ length: 12 }, (_, i) => `src/m${i}.ts`),
  ];
  render(<FilesSummary files={changed(paths)} />);
  expect(screen.getByText("208 files changed — mostly docs (196)")).toBeInTheDocument();
  const list = screen.getByRole("list", { name: "Files changed" });
  expect(list).toHaveTextContent("docs196+196 −0");
  expect(list).toHaveTextContent("src12+12 −0");
  expect(screen.getByText("m3.ts")).toHaveAttribute("title", "src/m3.ts");
});

test("files summary: an even spread claims no folder", () => {
  const paths = ["a", "b", "c"].flatMap((d) => Array.from({ length: 4 }, (_, i) => `${d}/f${i}.py`));
  render(<FilesSummary files={changed(paths)} />);
  expect(screen.getByText("12 files changed")).toBeInTheDocument();
  expect(screen.queryByText(/mostly/)).toBeNull();
  cleanup();
  const half = [
    ...Array.from({ length: 6 }, (_, i) => `a/f${i}`),
    ...Array.from({ length: 6 }, (_, i) => `b/f${i}`),
  ];
  render(<FilesSummary files={changed(half)} />);
  expect(screen.getByText("12 files changed")).toBeInTheDocument();
  expect(screen.queryByText(/mostly/)).toBeNull();
});

test("Send queues; only the overflow item interrupts", async () => {
  const calls = renderRun({}, { "POST /api/runs/r_1/send": () => json({ status: "queued" }) });
  const modes = () =>
    calls.filter((c) => c.path === "/api/runs/r_1/send").map((c) => (c.body as { mode: string }).mode);
  const box = await screen.findByLabelText("Message to the agent");
  expect(box).toHaveAttribute("placeholder", "Message Builder…");
  await userEvent.type(box, "one");
  await userEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(modes()).toEqual(["queue"]));
  expect(calls.some((c) => c.path === "/api/runs/r_1/interrupt")).toBe(false);
  await userEvent.type(box, "two");
  await userEvent.click(screen.getByText("More send options"));
  await userEvent.click(screen.getByRole("button", { name: "Send now (interrupts current step)" }));
  await waitFor(() => expect(modes()).toEqual(["queue", "interrupt"]));
});

test("Details holds repo, branch, account, run id and the heartbeat", async () => {
  renderRun({
    heartbeat: {
      last_output_at: null,
      last_tool_at: null,
      last_git_change_at: null,
      minutes_since_output: 2,
      minutes_since_tool: null,
      minutes_since_git_change: null,
      open_tool: null,
      open_tools: 0,
      cpu: "unknown",
      git_probe: "ok",
      stalls: 0,
      updated_at: minutesAgo(0),
    },
  });
  const summary = await screen.findByText("Details");
  const details = summary.closest("details")!;
  await waitFor(() => expect(within(details).getByLabelText("Repo")).toHaveTextContent("app"));
  expect(within(details).getByLabelText("Worker")).toHaveTextContent(
    "claude · claude-a · build · branch sb/t_1",
  );
  expect(within(details).getByLabelText("Heartbeat")).toHaveTextContent("last output 2 min ago");
  expect(details).toHaveTextContent("r_1");
});
// end repolish Task 11

// repolish final fix (B-M5): while its task loads the title reads Loading…, not the task id
test("the task id is never shown as the title while the task loads", async () => {
  api({ "GET /api/tasks/t_1": () => new Promise<Response>(() => {}) });
  open();
  const loading = await screen.findByRole("status", { name: "Loading the task" });
  expect(loading.closest(".run-title")).not.toBeNull();
  expect(document.querySelector(".run-title")?.textContent).not.toContain("t_1");
});
// end repolish final fix

// P2e Task 6: the run's oldest open question docks above the steer box.
// Failure modes written first: the newest question docks; the counter is
// missing or wrong; a gone run still shows dead Allow buttons.
test("the oldest open question docks above the steer box with a counter", async () => {
  api({
    "GET /api/inbox": () =>
      json({
        questions: [
          question({ id: "q_new", run_id: "r_1", created_at: "2026-10-07T14:09:00+00:00" }),
          question({ id: "q_old", run_id: "r_1", created_at: "2026-10-07T14:01:00+00:00" }),
        ],
        runs: [],
      }),
  });
  open();
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  expect(within(dock).getByTestId("dock-count")).toHaveTextContent("1 of 2");
  expect(dock.querySelector('[data-question-id="q_old"]')).not.toBeNull();
  expect(dock.querySelector('[data-question-id="q_new"]')).toBeNull();
  const box = screen.getByLabelText("Message to the agent");
  expect(dock.compareDocumentPosition(box) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("a question of a run that is gone says so, with no buttons", async () => {
  api({
    "GET /api/runs/r_1": () => json({ ...run({ status: "stopped" }), events: [] }),
    "GET /api/inbox": () => json({ questions: [question({ run_id: "r_1" })], runs: [] }),
  });
  open();
  const dock = await screen.findByRole("region", { name: "Needs your answer" });
  expect(dock).toHaveTextContent(/no longer be answered/);
  expect(within(dock).queryByRole("button")).toBeNull();
});

// P2e final fix: a failed refetch kept nothing; the run stays with a notice above it.
test("a failed refetch keeps the run on screen under an error notice with Retry", async () => {
  let fail = false;
  api({ "GET /api/runs/r_1": () => (fail ? json({ detail: "boom" }, 500) : json({ ...run(), events: [] })) });
  const { client, container } = open();
  expect(await screen.findByText("Reading the code")).toBeInTheDocument();
  fail = true;
  await act(async () => {
    await client.refetchQueries();
  });
  expect(await screen.findByRole("button", { name: /Retry/ })).toBeInTheDocument();
  expect(container.querySelector("[data-run-id='r_1']")).not.toBeNull();
  expect(screen.getByText("Reading the code")).toBeInTheDocument();
});

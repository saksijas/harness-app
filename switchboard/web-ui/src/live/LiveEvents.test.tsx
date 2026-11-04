import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";
import { keys, prWatchKeys, stackKeys } from "../api/queries";
import { situationKeys } from "../api/situation"; // 050 Task 3
import type { ActivityPage, ApiEvent } from "../api/types";
import { event } from "../test/fixtures";
import { FakeEventSource, latestSource } from "../test/utils";
import { LiveEventsProvider, appendActivity, keysFor, useLiveEvents, useLiveStatus } from "./LiveEvents";

describe("keysFor", () => {
  // 050 Task 3 (plan Q13): the task card follows a run's status, a step, a
  // pause or resume, any question and any task event; not a tool call
  test("refreshes the task card on what can change it", () => {
    for (const e of [
      event({ kind: "run.status" }),
      event({ subject_type: "workflow", subject_id: "wf_1", kind: "step.state" }),
      event({ subject_type: "workflow", subject_id: "wf_1", kind: "workflow.paused" }),
      event({ subject_type: "workflow", subject_id: "wf_1", kind: "workflow.resumed" }),
      event({ subject_type: "question", subject_id: "q_1", kind: "question.raised" }),
      event({ subject_type: "task", subject_id: "t_1", kind: "task.restarted_as" }),
    ])
      expect(keysFor(e)).toContainEqual(situationKeys.all);
    expect(keysFor(event({ kind: "run.tool" }))).not.toContainEqual(situationKeys.all);
  });

  test("maps each event to the views it changes", () => {
    expect(keysFor(event({ kind: "run.tool" }))).toEqual([
      keys.overview,
      keys.run("r_1"),
      keys.files("r_1"),
      keys.tasks,
      keys.home, // P2e Task 5: Home and the Tasks list follow the overview
      keys.taskList,
      keys.boards, // Pair Task 17: the board follows Home
    ]);
    // Run events refresh every open task view (the run's task id is not in
    // the event), so task detail stays live.
    expect(keysFor(event({ kind: "run.message" }))).toContainEqual(keys.tasks);
    expect(keysFor(event({ kind: "run.status" }))).toContainEqual(keys.inbox);
    // A worker's account frees up or fills when its run changes status.
    expect(keysFor(event({ kind: "run.status" }))).toContainEqual(keys.accounts);
    // Pair Task 21: a run's status moves the Feed; a tool call does not
    expect(keysFor(event({ kind: "run.status" }))).toContainEqual(keys.feed);
    expect(keysFor(event({ subject_type: "task", subject_id: "t_1", kind: "task.acknowledged" }))).toContainEqual(keys.feed);
    // workspace Task 5: the tree follows a run's status, any task event and a
    // pause or resume (run.message refreshes it through its own 2 s throttle,
    // useWorkspaceTree); a tool call, a plain message or a step does not
    for (const e of [
      event({ kind: "run.status" }),
      event({ subject_type: "task", subject_id: "t_1", kind: "task.created" }),
      event({ subject_type: "workflow", subject_id: "wf_1", kind: "workflow.paused" }),
      event({ subject_type: "workflow", subject_id: "wf_1", kind: "workflow.resumed" }),
    ])
      expect(keysFor(e)).toContainEqual(keys.workspaceTree);
    for (const e of [
      event({ kind: "run.tool" }),
      event({ kind: "run.message" }),
      event({ subject_type: "workflow", subject_id: "wf_1", kind: "step.state" }),
    ])
      expect(keysFor(e)).not.toContainEqual(keys.workspaceTree);
    // end workspace Task 5
    // A raised question names its run: that run view refreshes.
    expect(
      keysFor(
        event({ subject_type: "question", subject_id: "q_1", kind: "question.raised", data: { run_id: "r_9" } }),
      ),
    ).toEqual([keys.inbox, keys.overview, keys.question("q_1"), keys.run("r_9"), keys.approvals, keys.home, keys.taskList, keys.feed, keys.boards, situationKeys.all]); // Pair Task 21: feed; Pair Task 17: boards; 050 Task 3: the card
    // An answer does not name its run: every open run view refreshes.
    // chat approvals: and the chat's approval cards (a card collapses).
    expect(
      keysFor(event({ subject_type: "question", subject_id: "q_1", kind: "question.answered", data: {} })),
    ).toEqual([keys.inbox, keys.overview, keys.question("q_1"), keys.runs, keys.approvals, keys.home, keys.taskList, keys.feed, keys.boards, situationKeys.all]); // Pair Task 21: feed; Pair Task 17: boards; 050 Task 3: the card
    // chat approvals: an "Always allow" grant's confirmation line.
    expect(keysFor(event({ subject_type: "grant", subject_id: "gr_1", kind: "approval.always" }))).toEqual([
      keys.approvals,
    ]);
    // 051 Task 4: a message also moves its session's count and title
    expect(keysFor(event({ subject_type: "message", subject_id: "m_1" }))).toEqual([
      keys.conversation,
      keys.chatSessions,
    ]);
    expect(
      keysFor(event({ subject_type: "chat_session", subject_id: "cs_1", kind: "chat.session_switched" })),
    ).toEqual([keys.conversation, keys.chatSessions]);
    // end 051 Task 4
    expect(keysFor(event({ subject_type: "auth", subject_id: "me@example.com" }))).toEqual([]);
    // M4 Task 19: a workflow event refreshes task views (the timeline), the
    // inbox and that workflow's own queries; a workflow question also
    // refreshes task views.
    expect(keysFor(event({ subject_type: "workflow", subject_id: "wf_1", kind: "step.state" }))).toEqual([
      keys.overview,
      keys.inbox,
      keys.tasks,
      keys.workflow("wf_1"),
      stackKeys.all, // M4b final fix 12 (deliberate): stack steps move on it
      keys.home,
      keys.taskList,
      keys.feed, // Pair Task 21
      keys.boards, // Pair Task 17: the board follows Home
      situationKeys.all, // 050 Task 3: the task card
    ]);
    expect(
      keysFor(
        event({ subject_type: "question", subject_id: "q_2", kind: "question.raised", data: { workflow_id: "wf_1" } }),
      ),
    ).toEqual([keys.inbox, keys.overview, keys.question("q_2"), keys.runs, keys.tasks, keys.workflow("wf_1"), keys.home, keys.taskList, keys.feed, keys.boards, situationKeys.all]); // Pair Task 21: feed; Pair Task 17: boards; 050 Task 3: the card
    // M3c: a repo add refreshes the repo list, the picker and its status.
    expect(keysFor(event({ subject_type: "repo", subject_id: "app", kind: "repo.added" }))).toEqual([
      keys.repos,
      keys.githubRepos,
      keys.repoAdd("app"),
    ]);
    // P2e final fix: a PR watch event refreshes the watch list, Home, the Tasks list and task pages
    for (const kind of ["pr_watch.checks", "pr_watch.stopped", "pr_watch.merged"]) {
      expect(keysFor(event({ subject_type: "pr_watch", subject_id: "pw_1", kind }))).toEqual([
        prWatchKeys.all,
        keys.home,
        keys.taskList,
        keys.tasks,
        keys.feed, // Pair Task 21
        keys.boards, // Pair Task 17
      ]);
    }
    // P2e Task 5: a snooze, pin or top on the Tasks list
    expect(keysFor(event({ subject_type: "tasklist", subject_id: "t_1", kind: "tasklist.pinned" }))).toEqual([
      keys.home,
      keys.taskList,
      keys.boards, // Pair Task 17: the board follows Home
    ]);
  });
});

test("appendActivity adds a run event once, only to a loaded feed", () => {
  const client = new QueryClient();
  appendActivity(client, event({ id: 5 }));
  expect(client.getQueryData(keys.activity("r_1"))).toBeUndefined();
  client.setQueryData<ActivityPage>(keys.activity("r_1"), { events: [], next_before: null });
  appendActivity(client, event({ id: 5 }));
  appendActivity(client, event({ id: 5 }));
  appendActivity(client, event({ id: 6, subject_type: "question", subject_id: "q_1" }));
  expect(client.getQueryData<ActivityPage>(keys.activity("r_1"))?.events.map((e) => e.id)).toEqual([
    5,
  ]);
});

function Probe({ seen }: { seen: ApiEvent[] }) {
  useLiveEvents((e) => seen.push(e));
  return <p>{useLiveStatus()}</p>;
}

function mount(client: QueryClient, seen: ApiEvent[] = []) {
  vi.stubGlobal("EventSource", FakeEventSource);
  return render(
    <QueryClientProvider client={client}>
      <LiveEventsProvider flushMs={50} retryMs={1000}>
        <Probe seen={seen} />
      </LiveEventsProvider>
    </QueryClientProvider>,
  );
}

test("events reach listeners and invalidations are batched", async () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const seen: ApiEvent[] = [];
  mount(client, seen);
  const source = latestSource();
  expect(source.url).toBe("/api/events/stream");
  act(() => source.open());
  expect(screen.getByText("live")).toBeInTheDocument();
  act(() => {
    for (let id = 1; id <= 20; id++) source.emit(event({ id, kind: "run.tool" }));
  });
  expect(seen).toHaveLength(20);
  expect(invalidate).not.toHaveBeenCalled();
  await act(async () => vi.advanceTimersByTime(60));
  // One refetch per distinct view, not one per tool call.
  expect(invalidate.mock.calls.map(([filters]) => filters?.queryKey)).toEqual([
    keys.overview,
    keys.run("r_1"),
    keys.files("r_1"),
    keys.tasks,
    keys.home, // P2e Task 5
    keys.taskList,
    keys.boards, // Pair Task 17: the board follows Home
  ]);
});

test("a throwing listener does not stop the others", () => {
  const client = new QueryClient();
  const seen: ApiEvent[] = [];
  vi.stubGlobal("EventSource", FakeEventSource);
  const error = vi.spyOn(console, "error").mockImplementation(() => {});
  function Thrower() {
    useLiveEvents(() => {
      throw new Error("boom");
    });
    return null;
  }
  render(
    <QueryClientProvider client={client}>
      <LiveEventsProvider flushMs={50} retryMs={1000}>
        <Thrower />
        <Probe seen={seen} />
      </LiveEventsProvider>
    </QueryClientProvider>,
  );
  const source = latestSource();
  act(() => source.emit(event({ id: 1 })));
  act(() => source.emit(event({ id: 2 })));
  expect(seen.map((e) => e.id)).toEqual([1, 2]);
  expect(error).toHaveBeenCalled();
  error.mockRestore();
});

test("a reset refetches everything; a closed stream reconnects", async () => {
  vi.useFakeTimers();
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  mount(client);
  const first = latestSource();
  act(() => first.dispatch("reset"));
  expect(invalidate).toHaveBeenCalledWith();
  act(() => first.fail(false));
  expect(screen.getByText("connecting")).toBeInTheDocument();
  act(() => first.fail(true)); // e.g. HTTP 503: the browser gives up
  expect(screen.getByText("offline")).toBeInTheDocument();
  await act(async () => vi.advanceTimersByTime(1000));
  expect(FakeEventSource.instances).toHaveLength(2);
});

test("unmounting closes the stream", () => {
  const view = mount(new QueryClient());
  const source = latestSource();
  view.unmount();
  expect(source.readyState).toBe(FakeEventSource.CLOSED);
});

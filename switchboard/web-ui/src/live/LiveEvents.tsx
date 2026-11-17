import { type QueryClient, type QueryKey, useQueryClient } from "@tanstack/react-query";
import {
  type ReactNode,
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { agentKeys } from "../api/agents"; // 048 Task 5
import { notifyJobEvent } from "../api/jobs"; // 075d
import { situationKeys } from "../api/situation"; // 050 Task 3
import { crewDeskKeys } from "../api/crewDesk"; // 088 T10
import { ghIssueKeys, keys, linearKeys, prWatchKeys, stackKeys } from "../api/queries";
import type { ActivityPage, ApiEvent } from "../api/types";

export type LiveStatus = "connecting" | "live" | "offline";
type Listener = (event: ApiEvent) => void;

interface Live {
  status: LiveStatus;
  subscribe: (listener: Listener) => () => void;
  // Pair Task 17: the live stream's id from its `hello` frame (null until
  // then, and again while it reconnects): POST /api/focus names it.
  streamId: string | null;
}

const LiveContext = createContext<Live>({ status: "offline", subscribe: () => () => {}, streamId: null });

/** Which cached queries an event makes stale. */
export function keysFor(event: ApiEvent): QueryKey[] {
  // Pair Task 17: Home's board is built from the same rows as Home
  const stale = keysForBoard(event);
  const board = stale.some((k) => k[0] === keys.home[0]) ? [...stale, keys.boards] : stale;
  // workspace Task 5: the tree (run.message has its own throttle, useWorkspaceTree)
  const tree = movesTree(event) ? [...board, keys.workspaceTree] : board;
  // 048 Task 5: the Agents list and views (an agent session started or
  // ended, a run's status)
  const agents = movesAgents(event) ? [...tree, agentKeys.all] : tree;
  // 050 Task 3: the task card (plan Q13)
  const situation = movesSituation(event) ? [...agents, situationKeys.all] : agents;
  // 088 T10: a ruling, skip, verdict or refresh moves the Crew desk
  return event.subject_type === "crew_platform" ? [...situation, crewDeskKeys.all] : situation;
}

// 050 Task 3: what can change a task's card: a run's status, a step, a
// pause or resume, a question, any task event (the start-over links too)
function movesSituation(event: ApiEvent): boolean {
  if (event.subject_type === "run") return event.kind === "run.status";
  if (event.subject_type === "question" || event.subject_type === "task") return true;
  return event.kind.startsWith("step.") || event.kind === "workflow.paused" || event.kind === "workflow.resumed";
}

function movesAgents(event: ApiEvent): boolean {
  return event.subject_type === "agent" || (event.subject_type === "run" && event.kind === "run.status");
}

// workspace Task 5
function movesTree(event: ApiEvent): boolean {
  if (event.subject_type === "run") return event.kind === "run.status";
  if (event.subject_type === "task") return true;
  return event.kind === "workflow.paused" || event.kind === "workflow.resumed";
}
// end workspace Task 5

function keysForBoard(event: ApiEvent): QueryKey[] {
  // end Pair Task 17
  // Pair Task 21: the Feed reads the attention items and task events; a run's
  // status (a turn ended, a run started) and any task, question, workflow, PR
  // watch or inbox event may move it (not every tool call or message)
  const moves = event.subject_type === "run" ? event.kind === "run.status" : FEED_SUBJECTS.has(event.subject_type);
  const feed: QueryKey[] = moves ? [keys.feed] : [];
  // end Pair Task 21
  // Pair Task 24: the Decisions tab lists these two events
  if (event.kind === "task.created" || event.kind === "question.escalated") {
    return [...keysForRest(event), keys.decisions, ...feed];
  }
  return [...keysForRest(event), ...feed];
}

// Pair Task 21
const FEED_SUBJECTS = new Set(["task", "question", "workflow", "pr_watch", "inbox"]);
// end Pair Task 21

function keysForRest(event: ApiEvent): QueryKey[] {
  // end Pair Task 24
  // P2e Task 5: Home and the Tasks list are built from the same rows as the
  // overview, the inbox and the task views; the shelf's own events refresh them.
  if (event.subject_type === "tasklist") return [keys.home, keys.taskList];
  // P2e final fix: a PR watch moved (checks, comments, merged, stopped): the watch
  // list, Home, the Tasks list and every open task page show it.
  if (event.subject_type === "pr_watch") return [prWatchKeys.all, keys.home, keys.taskList, keys.tasks];
  const stale = baseKeysFor(event);
  const touched = [keys.overview, keys.inbox, keys.tasks].some((k) => stale.some((s) => s[0] === k[0]));
  return touched ? [...stale, keys.home, keys.taskList] : stale;
}

function baseKeysFor(event: ApiEvent): QueryKey[] {
  // end P2e Task 5
  const id = event.subject_id;
  switch (event.subject_type) {
    case "run": {
      const stale: QueryKey[] = [keys.overview, keys.run(id)];
      // A status change also frees or fills the worker's account.
      if (event.kind === "run.status") stale.push(keys.inbox, keys.files(id), keys.accounts);
      if (event.kind === "run.tool") stale.push(keys.files(id));
      // The event names the run, not its task: refresh every open task view
      // (inactive cached ones are only marked stale) so task detail stays live.
      stale.push(keys.tasks);
      return stale;
    }
    case "question": {
      // The run view shows its pending question. A raised question names its
      // run; an answer does not, so every open run view refreshes (the
      // resumed run also gets its own run.status event).
      const runId = event.data.run_id;
      const run = typeof runId === "string" ? keys.run(runId) : keys.runs;
      // M4 Task 19: a workflow question changes its task's timeline.
      const wfId = event.data.workflow_id;
      if (typeof wfId === "string") {
        return [keys.inbox, keys.overview, keys.question(id), run, keys.tasks, keys.workflow(wfId)];
      }
      // end M4 Task 19
      // chat approvals: the chat's cards (raised, answered, a note)
      return [keys.inbox, keys.overview, keys.question(id), run, keys.approvals];
    }
    // chat approvals: an "Always allow" grant posts its confirmation line
    case "grant":
      return [keys.approvals];
    // end chat approvals
    // M4 Task 19: every M4 event is on its workflow (plan decision).
    // M4b final fix 12: a stack review's steps move on its workflow too.
    case "workflow":
      return [keys.overview, keys.inbox, keys.tasks, keys.workflow(id), stackKeys.all];
    // end M4 Task 19
    case "task":
      return [keys.overview, keys.task(id)];
    case "queue":
      return [keys.overview];
    case "message":
      return [keys.conversation, keys.chatSessions]; // 051 Task 4: counts, titles
    // 051 Task 4: a session started, switched, renamed or archived
    case "chat_session":
      return [keys.conversation, keys.chatSessions];
    case "account":
      return [keys.accounts, keys.overview];
    case "repo": // M3c: a repo add (dashboard or CLI) progressed
      return [keys.repos, keys.githubRepos, keys.repoAdd(id)];
    // M4L Task 12: linear.seen/intake/admitted/issue_changed/detached/op are
    // on the issue (not its task): refresh the Linear views and every task view.
    case "linear":
      return [linearKeys.all, keys.inbox, keys.overview, keys.tasks];
    // end M4L Task 12
    // P2b Task 10: every GitHub issue event (rows and comment ops) has subject
    // gh_issue and the issue's node id, as Linear's.
    case "gh_issue":
      return [ghIssueKeys.all, keys.inbox, keys.overview, keys.tasks];
    // end P2b Task 10
    // M4b Task 16: stack.created/draft_task/findings/freshness/superseded.
    case "stack_review":
      return [stackKeys.all, keys.inbox];
    // end M4b Task 16
    // repolish Task 15: a snooze, clear or restore (here or in another tab)
    case "inbox":
      return [keys.inbox, keys.overview];
    // end repolish Task 15
    default:
      return [];
  }
}

/** The newest activity page holds at most this many events; older ones are
 * reached through its `next_before` ("Load older"). */
export const ACTIVITY_MAX = 500;

/** Live run events go straight into that run's activity feed (no refetch). */
export function appendActivity(client: QueryClient, event: ApiEvent): void {
  if (event.subject_type !== "run") return;
  client.setQueryData<ActivityPage>(keys.activity(event.subject_id), (page) => {
    if (!page || page.events.some((e) => e.id === event.id)) return page;
    const events = [...page.events, event];
    if (events.length <= ACTIVITY_MAX) return { ...page, events };
    const kept = events.slice(-ACTIVITY_MAX);
    return { ...page, events: kept, next_before: kept[0]?.id ?? null };
  });
}

interface Props {
  children: ReactNode;
  url?: string;
  /** Invalidations are batched: a burst of tool calls refetches once. */
  flushMs?: number;
  /** Delay before reconnecting after the server closed the stream for good. */
  retryMs?: number;
}

export function LiveEventsProvider({
  children,
  url = "/api/events/stream",
  flushMs = 300,
  retryMs = 5000,
}: Props) {
  const client = useQueryClient();
  const [status, setStatus] = useState<LiveStatus>("connecting");
  const [streamId, setStreamId] = useState<string | null>(null); // Pair Task 17
  const listeners = useRef(new Set<Listener>());

  useEffect(() => {
    let source: EventSource | undefined;
    let flushTimer: ReturnType<typeof setTimeout> | undefined;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let closed = false;
    const stale = new Map<string, QueryKey>();

    const flush = () => {
      flushTimer = undefined;
      for (const key of stale.values()) void client.invalidateQueries({ queryKey: key });
      stale.clear();
    };

    const connect = () => {
      source = new EventSource(url);
      source.onopen = () => setStatus("live");
      source.onmessage = (message: MessageEvent<string>) => {
        let event: ApiEvent;
        try {
          event = JSON.parse(message.data) as ApiEvent;
        } catch {
          return;
        }
        appendActivity(client, event);
        notifyJobEvent(event); // 075d: a job that finished
        for (const key of keysFor(event)) stale.set(JSON.stringify(key), key);
        flushTimer ??= setTimeout(flush, flushMs);
        for (const listener of listeners.current) {
          // One broken view must not keep the event from the others.
          try {
            listener(event);
          } catch (error) {
            console.error(error);
          }
        }
      };
      // The server has no cursor for us (first connect, or we were away too
      // long): refetch everything instead of replaying the backlog.
      source.addEventListener("reset", () => void client.invalidateQueries());
      // Pair Task 17: the stream's id (a new one after every reconnect)
      source.addEventListener("hello", (message: Event) => {
        try {
          const id = (JSON.parse((message as MessageEvent<string>).data) as { stream_id?: unknown }).stream_id;
          setStreamId(typeof id === "string" ? id : null);
        } catch {
          setStreamId(null);
        }
      });
      // end Pair Task 17
      source.onerror = () => {
        if (source?.readyState === EventSource.CLOSED) {
          // HTTP error (503: too many streams, 401/403: not via Tailscale):
          // the browser gives up, so we retry.
          setStatus("offline");
          if (!closed) retryTimer = setTimeout(connect, retryMs);
        } else {
          setStatus("connecting"); // the browser reconnects by itself
        }
        setStreamId(null); // Pair Task 17: the stream (and its focus) is gone
      };
    };

    connect();
    return () => {
      closed = true;
      source?.close();
      clearTimeout(flushTimer);
      clearTimeout(retryTimer);
    };
  }, [client, url, flushMs, retryMs]);

  const subscribe = useCallback((listener: Listener) => {
    listeners.current.add(listener);
    return () => {
      listeners.current.delete(listener);
    };
  }, []);

  return <LiveContext.Provider value={{ status, subscribe, streamId }}>{children}</LiveContext.Provider>;
}

export function useLiveStatus(): LiveStatus {
  return useContext(LiveContext).status;
}

// Pair Task 17
/** The live stream's id (its `hello`), null while there is none. */
export function useStreamId(): string | null {
  return useContext(LiveContext).streamId;
}
// end Pair Task 17

/** Call `listener` for every live event while the component is mounted. */
export function useLiveEvents(listener: Listener): void {
  const { subscribe } = useContext(LiveContext);
  const latest = useRef(listener);
  latest.current = listener;
  useEffect(() => subscribe((event) => latest.current(event)), [subscribe]);
}

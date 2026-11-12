import { keepPreviousData, useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useReducer, useRef } from "react";
import { api, unwrap } from "./client";
import type { Account, AddRepoStatus, Capacity, GithubRepos, GitHubIssuesStatus, LinearStatus, NewRepo } from "./types"; // P2b Task 10
import type { NewStackReview, StackReview } from "./types"; // M4b Task 16

/** Query keys; LiveEvents invalidates them as events arrive. */
export const keys = {
  me: ["me"] as const,
  // Pair Task 23
  worktrees: ["worktrees"] as const,
  // end Pair Task 23
  overview: ["overview"] as const,
  inbox: ["inbox"] as const,
  run: (id: string) => ["run", id] as const,
  /** Prefix of every run view. */
  runs: ["run"] as const,
  activity: (id: string) => ["activity", id] as const,
  files: (id: string) => ["files", id] as const,
  question: (id: string) => ["question", id] as const,
  task: (id: string) => ["task", id] as const,
  /** Prefix of every task view: run events refresh them all. */
  tasks: ["task"] as const,
  conversation: ["conversation"] as const,
  chatSessions: ["chat-sessions"] as const, // 051 Task 4
  accounts: ["accounts"] as const,
  repos: ["repos"] as const,
  // M3c Task 12
  githubRepos: ["github-repos"] as const,
  repoAdd: (alias: string) => ["repo-add", alias] as const,
  // M3c github login
  github: ["github"] as const,
  // M4 Task 19: every query of one delivery workflow starts with this.
  workflow: (id: string) => ["workflow", id] as const,
  candidates: (id: string) => ["workflow", id, "candidates"] as const,
  publication: (id: string) => ["workflow", id, "publication"] as const,
  output: (id: string, outputId: string) => ["workflow", id, "output", outputId] as const,
  approvals: ["approvals"] as const, // chat approvals
  home: ["home"] as const, // P2e Task 5
  taskList: ["task-list"] as const, // P2e Task 5
  // Pair Task 16: under the task prefix, so run events refresh it too
  card: (id: string) => ["task", id, "card"] as const,
  // end Pair Task 16
  // Pair Task 17: Home's board, with or without Idle; `boards` is the prefix
  board: (idle: boolean) => ["board", idle] as const,
  boards: ["board"] as const,
  // end Pair Task 17
  // Pair Task 24
  decisions: ["decisions"] as const,
  integrations: ["integrations"] as const,
  questionRouting: ["question-routing"] as const, // orchestrator first
  // end Pair Task 24
  // Pair Task 22: the Issues page, one list per tab
  issues: (tab: string) => ["issues", tab] as const,
  // end Pair Task 22
  // Pair Task 21: the Feed and its unread count (the nav badge)
  feed: ["feed"] as const,
  feedUnread: ["feed", "unread"] as const,
  // end Pair Task 21
  connectorApprovals: ["connector-approvals"] as const, // Connectors Task 8
  mcpInstalls: (state: string) => ["mcp-installs", state] as const, // 049 Task 10
  workspaceTree: ["workspace-tree"] as const, // workspace Task 5
  // workspace Task 7: under the task prefix, so run and workflow events refresh it
  control: (id: string) => ["task", id, "control"] as const,
  // workspace Task 8: a task's are under the task prefix (run events refresh them)
  worktreeDetail: (taskId: string) => ["task", taskId, "worktree"] as const,
  mainDetail: (alias: string) => ["worktree-main", alias] as const,
  fileDiff: (taskId: string, path: string) => ["task", taskId, "diff", path] as const,
  // workspace Task 9
  fileView: (taskId: string, path: string, line: number | null) => ["task", taskId, "file", path, line] as const,
};

// chat approvals: the approval cards of the orchestrator chat
export const useApprovals = () =>
  useQuery({ queryKey: keys.approvals, queryFn: () => unwrap(api.GET("/api/approvals")) });
// end chat approvals

export const useMe = () =>
  useQuery({ queryKey: keys.me, queryFn: () => unwrap(api.GET("/api/me")) });

export const useOverview = () =>
  useQuery({ queryKey: keys.overview, queryFn: () => unwrap(api.GET("/api/overview")) });

export const useInbox = () =>
  useQuery({ queryKey: keys.inbox, queryFn: () => unwrap(api.GET("/api/inbox")) });

export const useRun = (runId: string) =>
  useQuery({
    queryKey: keys.run(runId),
    queryFn: () => unwrap(api.GET("/api/runs/{run_id}", { params: { path: { run_id: runId } } })),
  });

export const useActivity = (runId: string) =>
  useQuery({
    queryKey: keys.activity(runId),
    queryFn: () =>
      unwrap(
        api.GET("/api/runs/{run_id}/activity", {
          params: { path: { run_id: runId }, query: { limit: 100 } },
        }),
      ),
  });

export const useFiles = (runId: string) =>
  useQuery({
    queryKey: keys.files(runId),
    queryFn: () =>
      unwrap(api.GET("/api/runs/{run_id}/files", { params: { path: { run_id: runId } } })),
  });

export const useQuestion = (questionId: string) =>
  useQuery({
    queryKey: keys.question(questionId),
    queryFn: () =>
      unwrap(
        api.GET("/api/questions/{question_id}", {
          params: { path: { question_id: questionId } },
        }),
      ),
  });

export const useTask = (taskId: string) =>
  useQuery({
    queryKey: keys.task(taskId),
    queryFn: () =>
      unwrap(api.GET("/api/tasks/{task_id}", { params: { path: { task_id: taskId } } })),
    enabled: taskId !== "",
  });

// 051 Task 4: one chat session's thread (`session` undefined: the current one)
export const useConversation = (session?: string) =>
  useQuery({
    queryKey: [...keys.conversation, session ?? "current"],
    queryFn: () => unwrap(api.GET("/api/conversation", { params: { query: { limit: 50, session } } })),
  });

/** How a check still running on the server is polled: every `baseMs` at
 * first, then waiting as long as the check has run so far (3 s, 3 s, 6 s,
 * 12 s, ...), never more than `capMs`, and not at all after `giveUpMs`. */
export interface CheckPoll {
  baseMs?: number;
  capMs?: number;
  giveUpMs?: number;
}

const CHECK_POLL = { baseMs: 3_000, capMs: 30_000, giveUpMs: 120_000 };

/** The wait before the next poll of a check that has run `elapsed` ms, or
 * false once it is given up. */
export function checkPollDelay(elapsed: number, poll: CheckPoll = {}): number | false {
  const { baseMs, capMs, giveUpMs } = { ...CHECK_POLL, ...poll };
  if (elapsed >= giveUpMs) return false;
  return Math.min(Math.max(baseMs, elapsed), capMs, giveUpMs - elapsed);
}

/** Accounts, and the checks still running on the server (`checking`, after
 * Check now answered before the probe finished). Those are polled with
 * backoff (see `CheckPoll`), so the result shows even without a live event;
 * a check polled for `giveUpMs` is given up (`givenUp`) so the row can be
 * checked again, and `restart` starts the clock again for a new check. */
export function useAccountChecks(poll: CheckPoll = {}) {
  const giveUpMs = poll.giveUpMs ?? CHECK_POLL.giveUpMs;
  // When each still-checking account was first seen checking.
  const since = useRef(new Map<string, number>());
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  const accounts = useQuery({
    queryKey: keys.accounts,
    queryFn: () => unwrap(api.GET("/api/accounts")),
    refetchInterval: (q) => {
      const now = Date.now();
      const checking = new Set(
        (q.state.data?.accounts ?? []).filter((a) => a.checking).map((a) => a.alias),
      );
      for (const alias of since.current.keys()) {
        if (!checking.has(alias)) since.current.delete(alias);
      }
      for (const alias of checking) {
        if (!since.current.has(alias)) since.current.set(alias, now);
      }
      // The newest check sets the pace; polling stops when all are given up.
      const started = [...since.current.values()].filter((t) => now - t < giveUpMs);
      if (started.length === 0) return false;
      return checkPollDelay(now - Math.max(...started), poll);
    },
  });
  const pending = [...since.current.values()].filter((t) => Date.now() - t < giveUpMs);
  const nextGiveUp = pending.length ? Math.min(...pending) + giveUpMs : null;
  // Re-render when a check is given up (no fetch marks that moment).
  useEffect(() => {
    if (nextGiveUp === null) return;
    const timer = setTimeout(rerender, Math.max(0, nextGiveUp - Date.now()));
    return () => clearTimeout(timer);
  }, [nextGiveUp]);
  const givenUp = (alias: string): boolean => {
    const t = since.current.get(alias);
    return t !== undefined && Date.now() - t >= giveUpMs;
  };
  const restart = (alias: string) => {
    since.current.delete(alias);
  };
  return { accounts, givenUp, restart };
}

/** Accounts (see `useAccountChecks`). */
export const useAccounts = (poll: CheckPoll = {}) => useAccountChecks(poll).accounts;

export const useRepos = () =>
  useQuery({
    queryKey: keys.repos,
    queryFn: () => unwrap(api.GET("/api/repos")),
    staleTime: Infinity,
  });

// accounts and repos (M3c Task 12)
/** Check now: probe one account. The answer (the result, or `checking: true`
 * when the probe outlasts the server's wait) replaces that row at once; the
 * list is refetched either way. */
export const useCheckAccount = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (alias: string) =>
      unwrap(api.POST("/api/accounts/{alias}/check", { params: { path: { alias } } })),
    onSuccess: (row: Account) =>
      client.setQueryData<Capacity>(keys.accounts, (data) =>
        data
          ? { ...data, accounts: data.accounts.map((a) => (a.alias === row.alias ? row : a)) }
          : data,
      ),
    onSettled: () => client.invalidateQueries({ queryKey: keys.accounts }),
  });
};

const githubRepos = (refresh: boolean): Promise<GithubRepos> =>
  unwrap(api.GET("/api/github/repos", { params: { query: { refresh } } }));

/** The repos the daemon's gh account can see (cached on the server). */
export const useGithubRepos = (enabled: boolean) =>
  useQuery({
    queryKey: keys.githubRepos,
    queryFn: () => githubRepos(false),
    enabled,
    retry: false,
    staleTime: 60_000,
  });

/** Ask gh again (bypasses the server cache). A failure (502) leaves the list
 * already shown in place; the mutation's error says why. */
export const useRefreshGithubRepos = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => githubRepos(true),
    onSuccess: (data) => client.setQueryData(keys.githubRepos, data),
  });
};

export const useAddRepo = () =>
  useMutation({
    mutationFn: (body: NewRepo) => unwrap(api.POST("/api/repos", { body })),
  });

/** States after which nothing changes by itself. */
const SETTLED = new Set(["added", "failed", "needs_root", "unknown"]);

/** Where an add stands; polled every `pollMs` until it settles. */
export const useRepoAddStatus = (alias: string | null, pollMs = 1500) =>
  useQuery({
    queryKey: keys.repoAdd(alias ?? ""),
    queryFn: async () =>
      (await unwrap(
        api.GET("/api/repos/{alias}/add-status", { params: { path: { alias: alias ?? "" } } }),
      )) as AddRepoStatus,
    enabled: alias !== null,
    retry: false,
    refetchInterval: (q) => (q.state.data && SETTLED.has(q.state.data.state) ? false : pollMs),
  });

// personas (Task 9)
/** Persona query keys, kept apart from `keys` so this block stays contiguous. */
export const personaKeys = {
  personas: (includeArchived: boolean) => ["personas", includeArchived] as const,
  /** Prefix of both persona lists (active only, and with archived). */
  personasAll: ["personas"] as const,
  plugins: ["plugins"] as const,
  repoSetup: (alias: string) => ["repo-setup", alias] as const,
};

export const usePersonas = (includeArchived: boolean) =>
  useQuery({
    queryKey: personaKeys.personas(includeArchived),
    queryFn: () =>
      unwrap(
        api.GET("/api/personas", { params: { query: { include_archived: includeArchived } } }),
      ),
    placeholderData: keepPreviousData, // P2e Task 2: the list dims while the other view loads
  });

export const usePlugins = () =>
  useQuery({ queryKey: personaKeys.plugins, queryFn: () => unwrap(api.GET("/api/plugins")) });

export const useRepoSetup = (alias: string) =>
  useQuery({
    queryKey: personaKeys.repoSetup(alias),
    queryFn: () =>
      unwrap(api.GET("/api/repos/{alias}/setup", { params: { path: { alias } } })),
    enabled: alias !== "",
  });

// M3c github login: signed in or the CLI command to run (the server caches
// gh's answer; the login itself never goes through the browser).
export const useGithub = () =>
  useQuery({
    queryKey: keys.github,
    queryFn: () => unwrap(api.GET("/api/github")),
    staleTime: 30_000,
  });
// end M3c github login

// M4 Task 19: a delivery's candidates (validations, receipts, verdicts),
// publication operations and step outputs (plans, build reports).
export const useCandidates = (wfId: string) =>
  useQuery({
    queryKey: keys.candidates(wfId),
    queryFn: () =>
      unwrap(api.GET("/api/workflows/{wf_id}/candidates", { params: { path: { wf_id: wfId } } })),
    enabled: wfId !== "",
  });

export const usePublication = (wfId: string, enabled = true) =>
  useQuery({
    queryKey: keys.publication(wfId),
    queryFn: () =>
      unwrap(api.GET("/api/workflows/{wf_id}/publication", { params: { path: { wf_id: wfId } } })),
    enabled: enabled && wfId !== "",
  });

/** An output never changes once stored: fetched once. */
export const useOutput = (wfId: string, outputId: string | null | undefined) =>
  useQuery({
    queryKey: keys.output(wfId, outputId ?? ""),
    queryFn: () =>
      unwrap(
        api.GET("/api/workflows/{wf_id}/outputs/{output_id}", {
          params: { path: { wf_id: wfId, output_id: outputId ?? "" } },
        }),
      ),
    enabled: wfId !== "" && Boolean(outputId),
    staleTime: Infinity,
  });
// end M4 Task 19

// M4L Task 12: Linear. Every Linear query starts with `linearKeys.all`, so a
// live `linear.*` event refreshes them together (LiveEvents).
export const linearKeys = {
  all: ["linear"] as const,
  status: ["linear", "status"] as const,
  issuesAll: ["linear", "issues"] as const,
  issues:(intake: readonly string[]) => ["linear", "issues", ...intake] as const,
};

/** The intake states that wait on the operator (the inbox's "Needs you").
 * M4L final fixes (17): not `waiting_slot` (nothing for the operator to do;
 * the Settings card counts those). */
export const LINEAR_NEEDS_YOU = ["needs_confirmation", "unroutable", "refused"] as const;

/** Never an error: Linear off is `on` false with the problem and fix. */
export const useLinearStatus = () =>
  useQuery({
    queryKey: linearKeys.status,
    queryFn: () => unwrap(api.GET("/api/linear")),
    staleTime: 30_000,
  });

/** Linear is on when the daemon has an intake (M4L final fixes (9): the
 * API's explicit `on`, no longer guessed from `max_open`). */
export const linearOn = (status: LinearStatus | undefined): boolean =>
  status !== undefined && status.on;

/** A 409 here means Linear is off: not retried, shown as nothing. */
export const useLinearIssues = (intake: readonly string[]) =>
  useQuery({
    queryKey: linearKeys.issues(intake),
    queryFn: () =>
      unwrap(api.GET("/api/linear/issues", { params: { query: { intake: [...intake] } } })),
    retry: false,
    placeholderData: keepPreviousData, // P2e Task 2
  });

function useLinearRefresh() {
  const client = useQueryClient();
  return () => {
    void client.invalidateQueries({ queryKey: linearKeys.all });
    void client.invalidateQueries({ queryKey: keys.tasks });
    void client.invalidateQueries({ queryKey: keys.inbox });
    void client.invalidateQueries({ queryKey: keys.overview });
  };
}

/** Start a `needs_confirmation` issue. */
export const useStartLinearIssue = () => {
  const refresh = useLinearRefresh();
  return useMutation({
    mutationFn: (issueId: string) =>
      unwrap(
        api.POST("/api/linear/issues/{issue_id}/start", {
          params: { path: { issue_id: issueId } },
        }),
      ),
    onSettled: refresh,
  });
};

/** The manual pick: an identifier, UUID or issue URL. */
export const useDeliverLinear = () => {
  const refresh = useLinearRefresh();
  return useMutation({
    mutationFn: (body: { issue: string; start: boolean }) =>
      unwrap(api.POST("/api/linear/deliver", { body })),
    onSettled: refresh,
  });
};

/** Poll now; the answer is the new status (kept, not refetched). The poll
 * may have changed the issue rows and the inbox. */
export const usePollLinear = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap(api.POST("/api/linear/poll")),
    onSuccess: (status: LinearStatus) => client.setQueryData(linearKeys.status, status),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: linearKeys.issuesAll });
      void client.invalidateQueries({ queryKey: keys.inbox });
    },
  });
};

/** A failed write-back op back to pending; the task page refreshes. */
export const useRetryLinearOp = () => {
  const refresh = useLinearRefresh();
  return useMutation({
    mutationFn: (opId: string) =>
      unwrap(api.POST("/api/linear/ops/{op_id}/retry", { params: { path: { op_id: opId } } })),
    onSettled: refresh,
  });
};
// end M4L Task 12

// P2b Task 10: GitHub issues. Every query starts with `ghIssueKeys.all`, so a
// live `gh_issue.*` event refreshes them together (LiveEvents).
export const ghIssueKeys = {
  all: ["github-issues"] as const,
  status: ["github-issues", "status"] as const,
  issuesAll: ["github-issues", "issues"] as const,
  issues: (intake: readonly string[]) => ["github-issues", "issues", ...intake] as const,
};

/** The intake states that wait on the operator: Start, or a refusal to read. */
export const GH_NEEDS_YOU = ["needs_confirmation", "refused"] as const;

/** Never an error: GitHub issues off is `on` false with the problem and fix. */
export const useGitHubIssuesStatus = () =>
  useQuery({
    queryKey: ghIssueKeys.status,
    queryFn: () => unwrap(api.GET("/api/github-issues")),
    staleTime: 30_000,
  });

export const githubIssuesOn = (status: GitHubIssuesStatus | undefined): boolean =>
  status !== undefined && status.on;

/** A 409 here means the intake is off: not retried, shown as nothing. */
export const useGitHubIssues = (intake: readonly string[]) =>
  useQuery({
    queryKey: ghIssueKeys.issues(intake),
    queryFn: () =>
      unwrap(api.GET("/api/github-issues/issues", { params: { query: { intake: [...intake] } } })),
    retry: false,
    placeholderData: keepPreviousData,
  });

function useGitHubIssuesRefresh() {
  const client = useQueryClient();
  return () => {
    void client.invalidateQueries({ queryKey: ghIssueKeys.all });
    void client.invalidateQueries({ queryKey: keys.tasks });
    void client.invalidateQueries({ queryKey: keys.inbox });
    void client.invalidateQueries({ queryKey: keys.overview });
  };
}

/** Start a `needs_confirmation` issue. */
export const useStartGitHubIssue = () => {
  const refresh = useGitHubIssuesRefresh();
  return useMutation({
    mutationFn: (nodeId: string) =>
      unwrap(
        api.POST("/api/github-issues/issues/{node_id}/start", {
          params: { path: { node_id: nodeId } },
        }),
      ),
    onSettled: refresh,
  });
};

/** The manual pick: owner/repo#N, alias#N or the issue URL. */
export const useDeliverGitHubIssue = () => {
  const refresh = useGitHubIssuesRefresh();
  return useMutation({
    mutationFn: (body: { issue: string; start: boolean }) =>
      unwrap(api.POST("/api/github-issues/deliver", { body })),
    onSettled: refresh,
  });
};

/** Poll now; the answer is the new status (kept, not refetched). */
export const usePollGitHubIssues = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap(api.POST("/api/github-issues/poll")),
    onSuccess: (status: GitHubIssuesStatus) => client.setQueryData(ghIssueKeys.status, status),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: ghIssueKeys.issuesAll });
      void client.invalidateQueries({ queryKey: keys.inbox });
    },
  });
};

/** A failed comment op back to pending; the task page refreshes. */
export const useRetryGitHubIssueOp = () => {
  const refresh = useGitHubIssuesRefresh();
  return useMutation({
    mutationFn: (opId: string) =>
      unwrap(
        api.POST("/api/github-issues/ops/{op_id}/retry", { params: { path: { op_id: opId } } }),
      ),
    onSettled: refresh,
  });
};
// end P2b Task 10

// M4b Task 16: stack reviews. Every stack query starts with `stackKeys.all`,
// so a live `stack_review` event refreshes them together (LiveEvents).
export const stackKeys = {
  all: ["stack-review"] as const,
  list: ["stack-review", "list"] as const,
  review: (id: string, snapshot?: string) => ["stack-review", id, snapshot ?? "latest"] as const,
  /** Prefix of every view of one review (any snapshot). */
  reviewAll: (id: string) => ["stack-review", id] as const,
  exported: (id: string, snapshot: string, pr: number | null) =>
    ["stack-review", id, "export", snapshot, pr ?? "all"] as const,
};

/** One review; polled every 5 s while its workflow runs (`pollMs`). */
export const useStackReview = (
  id: string,
  snapshot: string | undefined,
  refetchInterval: (data: StackReview | undefined) => number | false = () => false,
) =>
  useQuery({
    queryKey: stackKeys.review(id, snapshot),
    queryFn: () =>
      unwrap(
        api.GET("/api/stack-reviews/{review_id}", {
          params: { path: { review_id: id }, query: snapshot ? { snapshot } : {} },
        }),
      ),
    enabled: id !== "",
    refetchInterval: (q) => refetchInterval(q.state.data),
  });

export const useStackReviews = () =>
  useQuery({
    queryKey: stackKeys.list,
    queryFn: () => unwrap(api.GET("/api/stack-reviews", { params: { query: { limit: 50 } } })),
  });

export const useCreateStackReview = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: NewStackReview) => unwrap(api.POST("/api/stack-reviews", { body })),
    onSuccess: (review: StackReview) => {
      client.setQueryData(stackKeys.review(review.id), review);
      void client.invalidateQueries({ queryKey: stackKeys.list });
    },
  });
};

/** Start, rerun or check: each answers the review (latest snapshot), which
 * replaces the cached latest view. */
function useStackAction(id: string, action: "start" | "rerun" | "check", snapshot?: string) {
  const client = useQueryClient();
  const params = { params: { path: { review_id: id } } };
  const post = (): Promise<StackReview> => {
    if (action === "start") return unwrap(api.POST("/api/stack-reviews/{review_id}/start", params));
    if (action === "rerun") return unwrap(api.POST("/api/stack-reviews/{review_id}/rerun", params));
    // M4b final fix 10: check the snapshot shown (the latest when none).
    return unwrap(
      api.POST("/api/stack-reviews/{review_id}/check", {
        params: { path: { review_id: id }, query: snapshot ? { snapshot } : {} },
      }),
    );
  };
  return useMutation({
    mutationFn: post,
    onSuccess: (review: StackReview) => client.setQueryData(stackKeys.review(id, snapshot), review),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: stackKeys.reviewAll(id) });
      void client.invalidateQueries({ queryKey: keys.inbox });
      void client.invalidateQueries({ queryKey: keys.overview });
    },
  });
}

export const useStartStackReview = (id: string) => useStackAction(id, "start");
export const useRerunStackReview = (id: string) => useStackAction(id, "rerun");
export const useCheckStackReview = (id: string, snapshot?: string) =>
  useStackAction(id, "check", snapshot);

/** The export as Markdown text (one PR's section with `pr`). */
export const useStackExport = (id: string, snapshot: string, pr: number | null, enabled: boolean) =>
  useQuery({
    queryKey: stackKeys.exported(id, snapshot, pr),
    queryFn: async () =>
      (await unwrap(
        api.GET("/api/stack-reviews/{review_id}/export.md", {
          params: { path: { review_id: id }, query: pr === null ? { snapshot } : { snapshot, pr } },
          parseAs: "text",
        }),
      )) as string,
    enabled,
  });
// end M4b Task 16

// M4R Task 13: a task's Health. Its key starts with `keys.task(id)`, so the
// live events that refresh the task page (run, task, workflow) refresh it too.
export const taskHealthKey = (id: string) => ["task", id, "health"] as const;

export const useTaskHealth = (taskId: string) =>
  useQuery({
    queryKey: taskHealthKey(taskId),
    queryFn: () =>
      unwrap(api.GET("/api/tasks/{task_id}/health", { params: { path: { task_id: taskId } } })),
    enabled: taskId !== "",
    retry: false,
  });
// end M4R Task 13

// 031 Task 10: a composed task's notebook (Core's render, read-only). Its key
// starts with `keys.task(id)`, so the task events that refresh the page
// refresh it too. No retry: a 404 (not a composed task) is an answer.
export const taskNotebookKey = (id: string) => ["task", id, "notebook"] as const;

export const useTaskNotebook = (taskId: string, enabled = true) =>
  useQuery({
    queryKey: taskNotebookKey(taskId),
    queryFn: () =>
      unwrap(api.GET("/api/tasks/{task_id}/notebook", { params: { path: { task_id: taskId } } })),
    enabled: enabled && taskId !== "",
    retry: false,
  });
// end 031 Task 10

// plan view: a composed task's plan, one version (null: the latest). Its key
// starts with `keys.task(id)`, so the task events that refresh the page
// refresh it too. No retry: a 404 (no plan yet, no such version) is an answer.
export const composedPlanKey = (id: string, version: number | null) =>
  ["task", id, "plan", "composed", version] as const;

export const useComposedPlan = (taskId: string, version: number | null, enabled = true) =>
  useQuery({
    queryKey: composedPlanKey(taskId, version),
    queryFn: () =>
      unwrap(
        api.GET("/api/tasks/{task_id}/plan", {
          params: { path: { task_id: taskId }, query: version == null ? {} : { version } },
        }),
      ),
    enabled: enabled && taskId !== "",
    retry: false,
  });
// end plan view

// keep-plans: a task's saved plans (listed, then one's text). Keys start with
// `keys.task(id)`, so the live events that refresh the task page refresh them
// too. No retry: a 404 (an older server) is an answer.
export const taskPlansKey = (id: string) => ["task", id, "plans"] as const;

export const useTaskPlans = (taskId: string) =>
  useQuery({
    queryKey: taskPlansKey(taskId),
    queryFn: () =>
      unwrap(api.GET("/api/tasks/{task_id}/plans", { params: { path: { task_id: taskId } } })),
    enabled: taskId !== "",
    retry: false,
  });

export const useTaskPlan = (taskId: string, name: string | null) =>
  useQuery({
    queryKey: [...taskPlansKey(taskId), name] as const,
    queryFn: () =>
      unwrap(
        api.GET("/api/tasks/{task_id}/plans/{name}", {
          params: { path: { task_id: taskId, name: name ?? "" } },
        }),
      ),
    enabled: taskId !== "" && name !== null,
    retry: false,
    placeholderData: keepPreviousData, // P2e Task 2: the old version dims while a new one loads
  });
// end keep-plans

// Plan docs PR: the plan a plan-mode task's worktree holds now (404: none, so
// no retry), and Core's "Open docs PR". The key starts with `keys.task(id)`, so
// the live events that refresh the task page refresh it too.
export const livePlanKey = (id: string) => ["task", id, "plan", "live"] as const;

export const useLivePlan = (taskId: string, enabled = true) =>
  useQuery({
    queryKey: livePlanKey(taskId),
    queryFn: () =>
      unwrap(api.GET("/api/tasks/{task_id}/plan/live", { params: { path: { task_id: taskId } } })),
    enabled: enabled && taskId !== "",
    retry: false,
  });

export const useOpenDocsPr = (taskId: string) => {
  const client = useQueryClient();
  return useMutation({
    // The plan the operator read (sha256), and the findings they confirmed.
    mutationFn: (body: { sha256: string; allow_findings?: string }) =>
      unwrap(
        api.POST("/api/tasks/{task_id}/plan/docs-pr", { params: { path: { task_id: taskId } }, body }),
      ),
    onSettled: () => void client.invalidateQueries({ queryKey: keys.task(taskId) }),
  });
};
// end Plan docs PR

// M5 Task 11: a delivery's graph (asked for only while its panel is open) and
// the executor status for Settings. The graph key starts with
// `keys.workflow(id)`, so the workflow events that refresh the timeline
// refresh an open panel too. No retry: a 404/409 is an answer (an older
// server; deliveries off), not a blip.
export const graphKey = (wfId: string) => ["workflow", wfId, "graph"] as const;
export const executorStatusKey = ["executor"] as const;

export const useWorkflowGraph = (wfId: string) =>
  useQuery({
    queryKey: graphKey(wfId),
    queryFn: () =>
      unwrap(api.GET("/api/workflows/{wf_id}/graph", { params: { path: { wf_id: wfId } } })),
    enabled: wfId !== "",
    retry: false,
  });

export const useExecutorStatus = () =>
  useQuery({
    queryKey: executorStatusKey,
    queryFn: () => unwrap(api.GET("/api/executor")),
    retry: false,
  });
// end M5 Task 11

// repolish Task 15: the one Inbox. The key starts with `keys.inbox`, so every
// event that refreshes the old inbox (questions, runs, workflows, Linear,
// stack reviews) refreshes this list too.
export const inboxItemsKey = (cleared: boolean) => [...keys.inbox, "items", cleared] as const;

export const useInboxItems = (cleared = false) =>
  useQuery({
    queryKey: inboxItemsKey(cleared),
    queryFn: () => unwrap(api.GET("/api/inbox/items", { params: { query: { cleared } } })),
    placeholderData: keepPreviousData, // P2e Task 2
  });

/** Snooze, clear and restore one item by key. Each resolves when the server
 * answered and rejects with the ApiError (the page tells a 404, "the item went
 * away", from the rest); either way the list and the badge refetch. */
export function useInboxAction(): {
  snooze: (key: string, until: Date) => Promise<{ until: string }>;
  clear: (key: string) => Promise<unknown>;
  restore: (key: string) => Promise<unknown>;
} {
  const client = useQueryClient();
  const settle = <T,>(call: Promise<T>): Promise<T> =>
    call.finally(() => {
      void client.invalidateQueries({ queryKey: keys.inbox });
      void client.invalidateQueries({ queryKey: keys.overview });
      void client.invalidateQueries({ queryKey: keys.home }); // P2e Task 5
      void client.invalidateQueries({ queryKey: keys.boards }); // Pair Task 17
    });
  const path = (key: string) => ({ params: { path: { key } } });
  return {
    snooze: (key, until) =>
      settle(
        unwrap(
          api.POST("/api/inbox/items/{key}/snooze", { ...path(key), body: { until: until.toISOString() } }),
        ),
      ),
    clear: (key) => settle(unwrap(api.POST("/api/inbox/items/{key}/clear", path(key)))),
    restore: (key) => settle(unwrap(api.POST("/api/inbox/items/{key}/restore", path(key)))),
  };
}
// end repolish Task 15

// P1 Task 10: the work report of one task.
export const useTaskReport = (taskId: string) =>
  useQuery({
    queryKey: ["task-report", taskId] as const,
    queryFn: () =>
      unwrap(api.GET("/api/tasks/{task_id}/report", { params: { path: { task_id: taskId } } })),
    enabled: taskId !== "",
  });
// end P1 Task 10

// P2 Task 4: PR watches. The list refreshes after each action, on every
// `pr_watch` event on the live stream (P2e final fix, LiveEvents.keysFor), and
// every 30 s as a fallback.
export const prWatchKeys = { all: ["pr-watches"] as const };

export const usePrWatches = () =>
  useQuery({
    queryKey: prWatchKeys.all,
    queryFn: () => unwrap(api.GET("/api/pr-watches")),
    refetchInterval: 30_000,
  });

/** stop, rewatch or check; the list and the task cards refresh. */
export const usePrWatchAction = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, verb }: { id: string; verb: "stop" | "rewatch" | "check" | "e2e" }) => // 072: e2e
      unwrap(
        api.POST(`/api/pr-watches/{watch_id}/${verb}` as "/api/pr-watches/{watch_id}/stop", {
          params: { path: { watch_id: id } },
        }),
      ),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: prWatchKeys.all });
      void client.invalidateQueries({ queryKey: keys.tasks });
      // P2e Task 8 fix round 1: Home's Ready and the Tasks list show the watch too
      void client.invalidateQueries({ queryKey: keys.home });
      void client.invalidateQueries({ queryKey: keys.boards }); // Pair Task 17
      void client.invalidateQueries({ queryKey: keys.taskList });
    },
  });
};
// end P2 Task 4

// 081: the CI watcher's table of one watch, and its Poll now / Re-watch
export const ciKeys = { of: (id: string) => ["pr-watches", id, "ci"] as const };

export const useCi = (id: string) =>
  useQuery({
    queryKey: ciKeys.of(id),
    queryFn: () => unwrap(api.GET("/api/pr-watches/{watch_id}/ci", { params: { path: { watch_id: id } } })),
    placeholderData: keepPreviousData,
    // only while the watcher is on and the PR is watched: nothing else moves it
    refetchInterval: (q) => (q.state.data?.enabled && q.state.data.watching ? 30_000 : false),
  });

export const useCiAction = (id: string) => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (verb: "poll" | "rewatch") => {
      if (verb === "poll") {
        await unwrap(api.POST("/api/pr-watches/{watch_id}/check", { params: { path: { watch_id: id } } }));
        return;
      }
      await unwrap(api.POST("/api/pr-watches/{watch_id}/ci/rewatch", { params: { path: { watch_id: id } } }));
    },
    onSettled: () => {
      for (const queryKey of [ciKeys.of(id), prWatchKeys.all, keys.tasks]) void client.invalidateQueries({ queryKey });
    },
  });
};
// end 081

// 071: the operator's Merge press (at the head the row shows) and its cancel
export const usePrMerge = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, head, cancel }: { id: string; head?: string; cancel?: boolean }) =>
      cancel
        ? unwrap(api.POST("/api/pr-watches/{watch_id}/merge/cancel", { params: { path: { watch_id: id } } }))
        : unwrap(
            api.POST("/api/pr-watches/{watch_id}/merge", {
              params: { path: { watch_id: id } },
              body: { head_sha: head ?? "" },
            }),
          ),
    onSettled: () => {
      for (const queryKey of [prWatchKeys.all, keys.tasks, keys.home, keys.boards, keys.taskList])
        void client.invalidateQueries({ queryKey });
    },
  });
};
// end 071

// P2e Task 5: Home (one request, cached 5 s on the server) and the Tasks list.
// Both keep the previous data while a refetch runs or fails.
export const useHome = () =>
  useQuery({
    queryKey: keys.home,
    queryFn: () => unwrap(api.GET("/api/home")),
    placeholderData: keepPreviousData,
    staleTime: 5_000,
  });

export const useTaskList = () =>
  useQuery({
    queryKey: keys.taskList,
    queryFn: () => unwrap(api.GET("/api/task-list")),
    placeholderData: keepPreviousData,
  });

export type ShelfVerb = "wake" | "pin" | "unpin" | "top" | "done" | "undone";

/** Snooze, wake, pin, unpin, move to top, and Done for a task already closed
 * (a delivery whose PR is open). Each resolves when the server answered;
 * the Tasks list and Home refetch either way. */
export function useTaskShelf(): {
  snooze: (taskId: string, until: Date) => Promise<{ until: string }>;
  act: (taskId: string, verb: ShelfVerb) => Promise<unknown>;
} {
  const client = useQueryClient();
  const settle = <T,>(call: Promise<T>): Promise<T> =>
    call.finally(() => {
      void client.invalidateQueries({ queryKey: keys.taskList });
      void client.invalidateQueries({ queryKey: keys.home });
      void client.invalidateQueries({ queryKey: keys.boards }); // Pair Task 17
    });
  const path = (taskId: string) => ({ params: { path: { task_id: taskId } } });
  return {
    snooze: (taskId, until) =>
      settle(
        unwrap(
          api.POST("/api/task-list/{task_id}/snooze", { ...path(taskId), body: { until: until.toISOString() } }),
        ),
      ),
    act: (taskId, verb) =>
      settle(unwrap(api.POST(`/api/task-list/{task_id}/${verb}` as "/api/task-list/{task_id}/pin", path(taskId)))),
  };
}
// end P2e Task 5

// P2c Task 7: helper agents. The list is part of the task (`TaskDetail.helpers`);
// the brief and the result are text an agent wrote, fetched only when asked for.
export const helperTextKey = (id: string) => ["helper-text", id] as const;

export const useHelperText = (helperId: string, enabled: boolean) =>
  useQuery({
    queryKey: helperTextKey(helperId),
    queryFn: () =>
      unwrap(api.GET("/api/helpers/{helper_id}/text", { params: { path: { helper_id: helperId } } })),
    enabled,
  });

/** Start or dismiss an `implement` proposal (its draft task). Each rejects with
 * the ApiError (a 409 says why in plain words); either way every view refetches. */
export function useProposalAction(): {
  start: (helperId: string) => Promise<unknown>;
  dismiss: (helperId: string) => Promise<unknown>;
} {
  const client = useQueryClient();
  const settle = <T,>(call: Promise<T>): Promise<T> =>
    call.finally(() => {
      for (const queryKey of [keys.inbox, keys.overview, keys.home, keys.taskList, keys.boards, keys.tasks]) // Pair Task 17
        void client.invalidateQueries({ queryKey });
    });
  const path = (helper_id: string) => ({ params: { path: { helper_id } } });
  return {
    start: (id) => settle(unwrap(api.POST("/api/helpers/{helper_id}/start", path(id)))),
    dismiss: (id) => settle(unwrap(api.POST("/api/helpers/{helper_id}/dismiss", path(id)))),
  };
}
// end P2c Task 7

// P5a Task 8: the Improve page
export const improveKeys = {
  page: ["improve"] as const,
  bucket: ["improve", "bucket"] as const,
};

export const useImprove = () =>
  useQuery({ queryKey: improveKeys.page, queryFn: () => unwrap(api.GET("/api/improve")) });

export const useBucket = () =>
  useQuery({ queryKey: improveKeys.bucket, queryFn: () => unwrap(api.GET("/api/improve/bucket")) });

export const useSaveBucket = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (body: { text: string; etag: string }) => unwrap(api.PUT("/api/improve/bucket", { body })),
    onSuccess: (saved) => client.setQueryData(improveKeys.bucket, saved),
  });
};

export const usePasteIdeas = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (text: string) => unwrap(api.POST("/api/improve/paste", { body: { text } })),
    onSettled: () => client.invalidateQueries({ queryKey: improveKeys.page }),
  });
};

/** `confirmUnmeasured` is the second, separate yes; it is never sent as true by default. */
export const useStartIdea = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({ id, confirmUnmeasured }: { id: string; confirmUnmeasured: boolean }) =>
      unwrap(
        api.POST("/api/improve/findings/{finding_id}/start", {
          params: { path: { finding_id: id } },
          body: { confirm_unmeasured: confirmUnmeasured },
        }),
      ),
    onSettled: () => client.invalidateQueries({ queryKey: improveKeys.page }),
  });
};

export const dismissIdea = (id: string) =>
  unwrap(api.POST("/api/improve/findings/{finding_id}/dismiss", { params: { path: { finding_id: id } } }));
// end P5a Task 8

// asks Task 5: Make this grant. Only the idea's id is sent: Core recomputes the
// offer itself. The grants list changes too (Settings → Permission grants).
export const useGrantIdea = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      unwrap(api.POST("/api/improve/findings/{finding_id}/grant", { params: { path: { finding_id: id } } })),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: improveKeys.page });
      void client.invalidateQueries({ queryKey: ["grants"] });
    },
  });
};
// end asks Task 5

// 032 Task 4: "Study a link" queues it for the Research Scout (nothing starts)
export const useQueueStudy = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (url: string) => unwrap(api.POST("/api/improve/studies", { body: { url } })),
    onSettled: () => client.invalidateQueries({ queryKey: improveKeys.page }),
  });
};
// end 032 Task 4

// 033 Task 4: the operator sees and edits what Switchboard learned
export type PrefChange =
  | { op: "add"; section: string; text: string }
  | { op: "edit"; id: string; text?: string; section?: string }
  | { op: "keep"; id: string }
  | { op: "delete"; id: string };

export const usePrefChange = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (c: PrefChange): Promise<unknown> => {
      if (c.op === "add") return unwrap(api.POST("/api/improve/prefs", { body: { section: c.section, text: c.text } }));
      const path = { params: { path: { pref_id: c.id } } };
      if (c.op === "edit")
        return unwrap(api.PUT("/api/improve/prefs/{pref_id}", { ...path, body: { text: c.text, section: c.section } }));
      if (c.op === "keep") return unwrap(api.POST("/api/improve/prefs/{pref_id}/keep", path));
      return unwrap(api.DELETE("/api/improve/prefs/{pref_id}", path));
    },
    onSettled: () => client.invalidateQueries({ queryKey: improveKeys.page }),
  });
};
// end 033 Task 4

// Pair Task 16: the shared task card, and the operator looking at the task
export const useTaskCard = (taskId: string) =>
  useQuery({
    queryKey: keys.card(taskId),
    queryFn: () => unwrap(api.GET("/api/tasks/{task_id}/card", { params: { path: { task_id: taskId } } })),
    enabled: taskId !== "",
  });

/** POST /api/tasks/{id}/ack once per task opened: its unread dot ends, and
 * every list that shows the dot is read again. */
export function useAckOnOpen(taskId: string): void {
  const client = useQueryClient();
  useEffect(() => {
    if (!taskId) return;
    let live = true;
    void unwrap(api.POST("/api/tasks/{task_id}/ack", { params: { path: { task_id: taskId } } })).then(
      () => {
        if (!live) return;
        // Pair Task 17: keys.boards (the board's unread dot)
        for (const key of [keys.card(taskId), keys.home, keys.taskList, keys.boards])
          void client.invalidateQueries({ queryKey: key });
      },
      () => undefined, // an ack that fails leaves the dot; the page still works
    );
    return () => {
      live = false;
    };
  }, [client, taskId]);
}
// end Pair Task 16

// Pair Task 17: Home as a board (GET /api/board). The data stays on screen
// while a refetch runs or fails (it refreshes on every run event).
export const useBoard = (idle: boolean) =>
  useQuery({
    queryKey: keys.board(idle),
    queryFn: () => unwrap(api.GET("/api/board", { params: { query: { idle } } })),
    placeholderData: keepPreviousData,
  });
// end Pair Task 17

// Pair Task 24: Chat's Decisions tab and Settings -> Integrations
/** GET /api/decisions, newest first; `fetchNextPage` loads the older rows. */
export const useDecisions = () =>
  useInfiniteQuery({
    queryKey: keys.decisions,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam }) =>
      unwrap(
        api.GET("/api/decisions", { params: { query: pageParam ? { before: pageParam, limit: 50 } : { limit: 50 } } }),
      ),
    getNextPageParam: (last) => last.next_before ?? undefined,
  });

export const useIntegrations = () =>
  useQuery({
    queryKey: keys.integrations,
    queryFn: () => unwrap(api.GET("/api/integrations")),
    staleTime: 30_000,
    refetchInterval: (q) => (q.state.data?.refreshing ? SNAPSHOT_POLL_MS : false), // 083 S2
  });
// end Pair Task 24
/* 083 S2: Integrations and Issues read a server snapshot. While it refreshes
 * the page asks again every SNAPSHOT_POLL_MS; Refresh starts one. */
export const SNAPSHOT_POLL_MS = 2_000;

export const useRefreshIntegrations = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap(api.POST("/api/integrations/refresh")),
    onSuccess: (data) => client.setQueryData(keys.integrations, data),
  });
};

export const useRefreshIssues = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => unwrap(api.POST("/api/issues/refresh")),
    onSettled: () => void client.invalidateQueries({ queryKey: ["issues"] }),
  });
};
/* end 083 */
// orchestrator first: who workers' questions ended with (last 7 days)
export const useQuestionRouting = () =>
  useQuery({
    queryKey: keys.questionRouting,
    queryFn: () => unwrap(api.GET("/api/question-routing")),
    staleTime: 30_000,
  });
// end orchestrator first
// Pair Task 22: the Issues page (GitHub issues and PRs, Linear issues)
export type IssueTab = "all" | "me" | "prs" | "issues";

export const useIssues = (tab: IssueTab) =>
  useQuery({
    queryKey: keys.issues(tab),
    queryFn: () => unwrap(api.GET("/api/issues", { params: { query: { tab } } })),
    placeholderData: keepPreviousData,
    staleTime: 30_000,
    refetchInterval: (q) => (q.state.data?.refreshing ? SNAPSHOT_POLL_MS : false), // 083 S2
  });

/** Start work: the operator's own chat message to the orchestrator. */
export const useStartWork = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (ref: string) => unwrap(api.POST("/api/issues/start", { body: { ref } })),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: ["issues"] });
      void client.invalidateQueries({ queryKey: keys.conversation });
    },
  });
};
// end Pair Task 22
// Pair Task 23: the Worktrees page. The rows are read fresh; the server caches
// disk use and the dirty flag for a minute.
export const useWorktrees = () =>
  useQuery({ queryKey: keys.worktrees, queryFn: () => unwrap(api.GET("/api/worktrees")) });

/** Close the task as cancelled and remove its worktree (or sweep a leftover). */
export const useCleanWorktree = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (taskId: string) =>
      unwrap(api.POST("/api/worktrees/cleanup", { body: { task_id: taskId } })),
    onSettled: () => {
      for (const key of [keys.worktrees, keys.taskList, keys.home, keys.boards]) // Pair Task 17
        void client.invalidateQueries({ queryKey: key });
    },
  });
};
// end Pair Task 23

// Pair Task 21: the Feed, one stream threaded by task. The first page holds
// the pinned (running) threads; "Older" pages follow `next_before`.
export const useFeed = () =>
  useInfiniteQuery({
    queryKey: [...keys.feed, "pages"] as const,
    initialPageParam: null as string | null,
    queryFn: ({ pageParam }) =>
      unwrap(api.GET("/api/feed", { params: { query: pageParam ? { before: pageParam, limit: 30 } : { limit: 30 } } })),
    getNextPageParam: (last) => last.next_before ?? undefined,
    // a wait shows after a minute with no event of its own: read again
    refetchInterval: 30_000,
  });

/** The nav badge: threads whose task is unread. */
export const useFeedUnread = () =>
  useQuery({ queryKey: keys.feedUnread, queryFn: () => unwrap(api.GET("/api/feed/unread")) });

/** Opening a thread: the attention gate's acknowledgement (POST
 * /api/tasks/{id}/ack); every view of the unread mark is read again. */
export const useAckThread = () => {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (taskId: string) =>
      unwrap(api.POST("/api/tasks/{task_id}/ack", { params: { path: { task_id: taskId } } })),
    onSettled: (_data, _error, taskId) => {
      for (const key of [keys.feed, ["board"], keys.card(taskId), keys.home, keys.taskList])
        void client.invalidateQueries({ queryKey: key });
    },
  });
};
// end Pair Task 21

// Connectors Task 8: the orchestrator's connector writes waiting for Allow /
// Deny. Polled while the page is open: the orchestrator waits for the answer.
export const useConnectorApprovals = () =>
  useQuery({
    queryKey: keys.connectorApprovals,
    queryFn: () => unwrap(api.GET("/api/connector-approvals")),
    refetchInterval: 3_000,
  });

export function useConnectorAnswer() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (args: { id: string; allow: boolean }) =>
      args.allow
        ? unwrap(
            api.POST("/api/connector-approvals/{approval_id}/allow", {
              params: { path: { approval_id: args.id } },
            }),
          )
        : unwrap(
            api.POST("/api/connector-approvals/{approval_id}/deny", {
              params: { path: { approval_id: args.id } },
            }),
          ),
    onSettled: () => void client.invalidateQueries({ queryKey: keys.connectorApprovals }),
  });
}
// end Connectors Task 8

// 049 Task 10: MCP servers installed from chat (web/mcp_installs_api.py).
// Polls every 2 s while a row is being installed or probed, else 5 s.
export const useMcpInstalls = (state: "open" | "active" | "all" = "open") =>
  useQuery({
    queryKey: keys.mcpInstalls(state),
    queryFn: () => unwrap(api.GET("/api/mcp-installs", { params: { query: { state } } })),
    refetchInterval: (query) =>
      query.state.data?.installs.some((i) => i.state === "installing" || i.state === "probing")
        ? 2_000
        : 5_000,
  });

export type McpInstallVerb = "approve" | "deny" | "retry" | "discard";

export function useMcpInstallAction() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (args: { id: string; verb: McpInstallVerb }) => {
      const params = { params: { path: { install_id: args.id } } };
      switch (args.verb) {
        case "approve":
          return unwrap(api.POST("/api/mcp-installs/{install_id}/approve", params));
        case "deny":
          return unwrap(api.POST("/api/mcp-installs/{install_id}/deny", params));
        case "retry":
          return unwrap(api.POST("/api/mcp-installs/{install_id}/retry", params));
        default:
          return unwrap(api.POST("/api/mcp-installs/{install_id}/discard", params));
      }
    },
    onSettled: () => void client.invalidateQueries({ queryKey: ["mcp-installs"] }),
  });
}

export function useMcpInstallSecrets() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (args: { id: string; values: Record<string, string> }) =>
      unwrap(
        api.POST("/api/mcp-installs/{install_id}/secrets", {
          params: { path: { install_id: args.id } },
          body: { values: args.values },
        }),
      ),
    onSettled: () => void client.invalidateQueries({ queryKey: ["mcp-installs"] }),
  });
}
// end 049 Task 10


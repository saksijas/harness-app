import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { Account, AddRepoStatus, Capacity, GithubRepos, NewRepo } from "./types";

/** Query keys; LiveEvents invalidates them as events arrive. */
export const keys = {
  me: ["me"] as const,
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
  accounts: ["accounts"] as const,
  repos: ["repos"] as const,
  // M3c Task 12
  githubRepos: ["github-repos"] as const,
  repoAdd: (alias: string) => ["repo-add", alias] as const,
};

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

export const useConversation = () =>
  useQuery({
    queryKey: keys.conversation,
    queryFn: () => unwrap(api.GET("/api/conversation", { params: { query: { limit: 50 } } })),
  });

/** Accounts. While a probe is still running on the server (`checking`, after
 * Check now answered before the probe finished) the list is polled every
 * `checkPollMs`, so the result shows even without a live event. */
export const useAccounts = (checkPollMs = 3000) =>
  useQuery({
    queryKey: keys.accounts,
    queryFn: () => unwrap(api.GET("/api/accounts")),
    refetchInterval: (q) =>
      q.state.data?.accounts.some((a) => a.checking) ? checkPollMs : false,
  });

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

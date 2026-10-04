import { useQuery } from "@tanstack/react-query";
import { api, unwrap } from "./client";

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

export const useAccounts = () =>
  useQuery({ queryKey: keys.accounts, queryFn: () => unwrap(api.GET("/api/accounts")) });

export const useRepos = () =>
  useQuery({
    queryKey: keys.repos,
    queryFn: () => unwrap(api.GET("/api/repos")),
    staleTime: Infinity,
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

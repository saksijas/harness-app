// 050 Task 3 (spec 2026-11-03-048-050 §5): the task card's queries. The
// card refetches on run, step, workflow, question and task events
// (LiveEvents, plan Q13).
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";

export const situationKeys = {
  /** Prefix of every card query: one event refreshes them all. */
  all: ["situation"] as const,
  one: (taskId: string) => ["situation", taskId] as const,
  explain: (askId: string) => ["situation", "explain", askId] as const,
};

export const useSituation = (taskId: string) =>
  useQuery({
    queryKey: situationKeys.one(taskId),
    queryFn: () => unwrap(api.GET("/api/tasks/{task_id}/situation", { params: { path: { task_id: taskId } } })),
  });

/** Explain: an Ask of kind explain about the card's run (spec §5). */
export const useExplain = () =>
  useMutation({
    mutationFn: (runId: string) =>
      unwrap(api.POST("/api/agents/{agent_id}/explain", { params: { path: { agent_id: runId } } })),
  });

/** The explain session's answer: its newest assistant entry, polled until
 * the session ends. */
export const useExplainAnswer = (askId: string | null) =>
  useQuery({
    queryKey: situationKeys.explain(askId ?? ""),
    enabled: askId !== null,
    queryFn: async () => {
      const id = askId ?? "";
      const [agent, page] = await Promise.all([
        unwrap(api.GET("/api/agents/{agent_id}", { params: { path: { agent_id: id } } })),
        unwrap(api.GET("/api/agents/{agent_id}/transcript", { params: { path: { agent_id: id } } })),
      ]);
      const answer = [...page.entries].reverse().find((e) => e.kind === "assistant");
      return { state: agent.state, text: answer?.body ?? null };
    },
    refetchInterval: (q) => (q.state.data && q.state.data.state !== "running" ? false : 2000),
  });

// 050 Task 7: Retry and Resume (spec §6), Core actions behind a confirm
export type RecoveryName = "retry" | "resume";

export function useRecoveryAction(taskId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (name: RecoveryName) => {
      const params = { params: { path: { task_id: taskId } } };
      return name === "retry"
        ? unwrap(api.POST("/api/tasks/{task_id}/retry", params))
        : unwrap(api.POST("/api/tasks/{task_id}/resume", params));
    },
    onSettled: () => void client.invalidateQueries({ queryKey: situationKeys.all }),
  });
}

// 050 Task 10: Start over (spec §6). keep_plan null keeps an approved plan
// when there is one (D9); false plans again.
export function useStartOver(taskId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (keepPlan: boolean | null) =>
      unwrap(
        api.POST("/api/tasks/{task_id}/start-over", {
          params: { path: { task_id: taskId } },
          body: { keep_plan: keepPlan },
        }),
      ),
    onSettled: () => void client.invalidateQueries({ queryKey: situationKeys.all }),
  });
}

// 048 Task 5 (spec 2026-11-03-048-050 §3.4-§3.6): the Agents API's queries.
// The list refetches on `agent.*` and `run.status` events (LiveEvents).
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { components } from "./schema";

type S = components["schemas"];
export type AgentRow = S["AgentRowOut"];
export type AgentDetail = S["AgentDetailOut"];
export type AgentsList = S["AgentsOut"];

export const agentKeys = {
  /** Prefix of every agents query: an agent event refreshes them all. */
  all: ["agents"] as const,
  list: ["agents", "list"] as const,
  one: (id: string) => ["agents", "one", id] as const,
  asks: (id: string) => ["agents", "asks", id] as const,
};

export const useAgents = () =>
  useQuery({
    queryKey: agentKeys.list,
    queryFn: () => unwrap(api.GET("/api/agents")),
  });

export const useAgent = (id: string) =>
  useQuery({
    queryKey: agentKeys.one(id),
    queryFn: () => unwrap(api.GET("/api/agents/{agent_id}", { params: { path: { agent_id: id } } })),
  });

/** The asks about one agent, oldest first; polled while one is answering. */
export const useAsks = (id: string) =>
  useQuery({
    queryKey: agentKeys.asks(id),
    queryFn: () => unwrap(api.GET("/api/agents/{agent_id}/asks", { params: { path: { agent_id: id } } })),
    refetchInterval: (q) => ((q.state.data ?? []).some((a) => a.state === "running") ? 2000 : false),
  });

export function useAsk(id: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (question: string) =>
      unwrap(api.POST("/api/agents/{agent_id}/ask", { params: { path: { agent_id: id } }, body: { question } })),
    onSettled: () => void client.invalidateQueries({ queryKey: agentKeys.asks(id) }),
  });
}

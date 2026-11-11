// 052 Task 6 (spec 2026-11-03-052 Controls): Home's Fleet section. crew's
// drain and stop-all and the captain queue (GET /api/crew, every 15 s), and
// the controls (POST /api/crew/{action}), which refetch it.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import { settleJob } from "./jobs"; // 075d
import type { components } from "./schema";

export type Crew = components["schemas"]["CrewOut"];
export type CrewFlag = components["schemas"]["CrewFlagOut"];
export type CrewAction = "drain" | "undrain" | "stop-all" | "stop-all-off";

export const crewKeys = { all: ["crew"] as const };

export const useCrew = () =>
  useQuery({
    queryKey: crewKeys.all,
    queryFn: () => unwrap(api.GET("/api/crew")),
    refetchInterval: 15_000,
  });

export function useCrewControl() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async ({ action, reason }: { action: CrewAction; reason?: string }) =>
      settleJob<Crew>(
        await unwrap(api.POST("/api/crew/{action}", { params: { path: { action } }, body: { reason: reason || null } })),
      ), // 075d: a job when the daemon runs slow calls as jobs
    onSuccess: (data) => client.setQueryData(crewKeys.all, data),
    onSettled: () => void client.invalidateQueries({ queryKey: crewKeys.all }),
  });
}

/** "ON since 2026-11-03 20:00 UTC by saksijas: night" */
export function flagText(f: CrewFlag): string {
  const why = f.reason ? `: ${f.reason}` : "";
  return `on since ${f.at.slice(0, 16).replace("T", " ")} UTC by ${f.by}${why}`;
}

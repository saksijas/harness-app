// 013 Task 4 (spec 2026-11-04-013 D8): a composed plan's tasks and the run's
// numbers (GET /api/tasks/{id}/plan-tasks; the id is the composed task's or one of
// its agents'). Polled while a task of it is still moving.
import { useQuery } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { components } from "./schema";

type S = components["schemas"];
export type PlanGraph = S["PlanGraphOut"];
export type PlanTask = S["PlanTaskOut"];

const MOVING = new Set(["pending", "building", "reviewing", "built"]); // 076b: reviewing

export const usePlanGraph = (id: string) =>
  useQuery({
    queryKey: ["plan", id],
    queryFn: () => unwrap(api.GET("/api/tasks/{task_id}/plan-tasks", { params: { path: { task_id: id } } })),
    retry: false,
    refetchInterval: (q) => ((q.state.data?.tasks ?? []).some((t) => MOVING.has(t.state)) ? 15_000 : false),
  });

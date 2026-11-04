// Review-outcome learning Task 3 (spec 2026-11-04-review-outcome-learning
// D7, D8): this week's review-learning brief (GET /api/review/learning), read
// by Home's Review learning card. Read-only.
import { useQuery } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { components } from "./schema";

export type ReviewLearning = components["schemas"]["ReviewLearningOut"];

export const useReviewLearning = () =>
  useQuery({
    queryKey: ["review", "learning"] as const,
    queryFn: () => unwrap(api.GET("/api/review/learning")),
    refetchInterval: 300_000,
  });

export const pct = (v: number | null | undefined): string =>
  v === null || v === undefined ? "n/a" : `${Math.round(v * 100)}%`;

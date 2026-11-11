// 077 Task 11: the PR reviews page's read-only API (GET /api/pr-reviews).
import { useQuery } from "@tanstack/react-query";
import { api, unwrap } from "./client";
import type { components } from "./schema";

type S = components["schemas"];
export type PrReviews = S["PrReviewsOut"];
export type PrReview = S["PrReviewOut"];

export const prReviewKeys = { all: ["pr-reviews"] as const, list: (state: string) => ["pr-reviews", state] as const };

/** `state` "" lists every request. */
export const usePrReviews = (state: string) =>
  useQuery({
    queryKey: prReviewKeys.list(state),
    queryFn: () => unwrap(api.GET("/api/pr-reviews", { params: { query: state ? { state } : {} } })),
    refetchInterval: 15_000,
  });
